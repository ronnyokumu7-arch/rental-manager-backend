"""The agency's side of partner contracts.

- send a contract (frozen from the agency's wording, the partnership's facts
  and each car's partner rate) for the partner to read and sign;
- send it again after the partner asks for changes;
- countersign once the partner has signed: this starts the partnership, or
  confirms one that is already running;
- cancel one that isn't signed yet;
- or upload a paper copy both sides signed by hand.

A new partnership only goes live through a signed contract.
"""
import logging
from datetime import date
from typing import Optional

from fastapi import APIRouter, Depends, File, Form, Query, Request, UploadFile, status
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import BadRequestError, ConflictError
from app.core.limiter import limiter
from app.db.database import get_db
from app.models.users import User
from app.partners.agency.deps import require_partner_admin
from app.partners.agency.lookups import agency_name, current_agreement, get_partner, local_today, open_assignments
from app.partners.contract_pdf import contract_pdf
from app.partners.contract_terms import build_terms, terms_hash
from app.partners.contracts import (
    ContractOut,
    SignIn,
    signer_name,
    check_intact,
    check_start_date,
    contract_out,
    decode_signature,
    get_contract,
    is_live,
    list_contracts,
    open_contract,
    reference,
    store_signature,
    stored_document_response,
)
from app.partners.documents import store_document
from app.partners.emails import send_partner_contract_email
from app.partners.models import (
    Partner,
    PartnerAgreement,
    PartnerAgreementStatus,
    PartnerContract,
    PartnerNotification,
    PartnerVehicleAssignment,
)
from app.partners.security import utcnow
from app.schemas.standard_response import success_with_data
from app.services.activity_logs.service import ActivityLogService

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/partners")


class SendIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    starts_on: Optional[date] = None


class CancelIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason: str = Field(..., min_length=3, max_length=500)


async def _log(db: AsyncSession, user: User, contract: PartnerContract, action: str, label: str, **details) -> None:
    await ActivityLogService.log(
        db=db, tenant_id=user.tenant_id, user_id=user.id, action=action, label=label,
        target_type="partner", target_id=contract.partner_id,
        details={"contract_id": contract.id, "reference": reference(contract), **details},
    )


def _tell_partner(db: AsyncSession, contract: PartnerContract, title: str, message: str) -> None:
    db.add(PartnerNotification(
        tenant_id=contract.tenant_id, partner_id=contract.partner_id, type="contract",
        title=title, message=message, action_url=f"/partner/contract/{contract.id}",
    ))


async def _email(partner: Partner, agency: str, kind: str) -> None:
    try:
        await send_partner_contract_email(partner.email, partner.full_name, agency, kind)
    except Exception:  # the contract is saved; an email failure must not undo it
        logger.exception("Partner contract email failed")


async def _frozen_terms(db: AsyncSession, user: User, partner: Partner, starts_on: Optional[date]) -> tuple[dict, date]:
    """The terms to send, and the start date they carry."""
    agreement = await current_agreement(db, user.tenant_id, partner.id)
    if is_live(agreement):
        start, payout_day = agreement.starts_on, agreement.payout_day  # an existing partnership signs its contract
    else:
        if starts_on is None:
            raise BadRequestError(
                title="Choose a start date",
                message="Choose the day the partnership starts. It sets the partner's monthly payday.",
                field_errors={"starts_on": "Required"},
            )
        check_start_date(starts_on, local_today(utcnow()), agreement)
        start, payout_day = starts_on, None
    # Every car the partner has now, including cars waiting for this contract.
    assignments = await open_assignments(db, user.tenant_id, partner.id)
    terms = await build_terms(
        db, tenant_id=user.tenant_id, partner=partner, starts_on=start, payout_day=payout_day, assignments=assignments
    )
    return terms, start


def _check_partner_reachable(partner: Partner) -> None:
    if not partner.is_active or partner.is_suspended:
        raise BadRequestError(
            title="Partner can't sign right now",
            message=f"{partner.full_name}'s account is suspended or inactive. Reactivate it first.",
        )


@router.get("/{partner_id}/contracts", response_model=list[ContractOut])
async def read_contracts(partner_id: int, user: User = Depends(require_partner_admin), db: AsyncSession = Depends(get_db)):
    await get_partner(db, user.tenant_id, partner_id)
    return [contract_out(c) for c in await list_contracts(db, user.tenant_id, partner_id)]


@router.get("/{partner_id}/contracts/preview")
async def preview_contract(
    partner_id: int,
    starts_on: Optional[date] = Query(default=None),
    user: User = Depends(require_partner_admin),
    db: AsyncSession = Depends(get_db),
):
    partner = await get_partner(db, user.tenant_id, partner_id)
    terms, start = await _frozen_terms(db, user, partner, starts_on)
    return {"starts_on": start.isoformat(), "terms": terms}


@router.post("/{partner_id}/contracts", status_code=status.HTTP_201_CREATED)
@limiter.limit("10/minute")
async def send_contract(
    request: Request,
    partner_id: int,
    payload: SendIn,
    user: User = Depends(require_partner_admin),
    db: AsyncSession = Depends(get_db),
):
    partner = await get_partner(db, user.tenant_id, partner_id, for_update=True)
    _check_partner_reachable(partner)
    if await open_contract(db, user.tenant_id, partner_id):
        raise ConflictError(title="A contract is already open", message="Finish or cancel the open contract first.")
    terms, start = await _frozen_terms(db, user, partner, payload.starts_on)
    now = utcnow()
    contract = PartnerContract(
        tenant_id=user.tenant_id, partner_id=partner.id, method="digital", status="sent", starts_on=start,
        terms=terms, terms_hash=terms_hash(terms), sent_at=now, sent_by=user.id, created_by=user.id,
    )
    db.add(contract)
    try:
        await db.flush()
    except IntegrityError:  # another admin opened one at the same moment
        await db.rollback()
        raise ConflictError(title="A contract is already open", message="Finish or cancel the open contract first.")
    await db.refresh(contract)
    agency = await agency_name(db, user.tenant_id)
    _tell_partner(db, contract, "Your contract is ready to sign",
                  f"{agency} sent you your partnership contract. Read it, then sign or ask for changes.")
    await _log(db, user, contract, "partner_contract_sent", "Partner Contract Sent", starts_on=str(start))
    await db.commit()
    await _email(partner, agency, "ready")
    return success_with_data(
        "Contract sent",
        f"{partner.full_name} can now read and sign it in their partner account. You'll countersign after they do.",
        {"contract": contract_out(contract).model_dump(mode="json")},
    )


@router.post("/{partner_id}/contracts/{contract_id}/resend")
@limiter.limit("10/minute")
async def resend_contract(
    request: Request,
    partner_id: int,
    contract_id: int,
    payload: SendIn,
    user: User = Depends(require_partner_admin),
    db: AsyncSession = Depends(get_db),
):
    partner = await get_partner(db, user.tenant_id, partner_id, for_update=True)
    _check_partner_reachable(partner)
    contract = await get_contract(db, user.tenant_id, partner_id, contract_id, for_update=True)
    if contract.status not in ("sent", "changes_requested"):
        raise BadRequestError(title="Can't send this again", message="Only a contract the partner hasn't signed can be sent again.")
    terms, start = await _frozen_terms(db, user, partner, payload.starts_on or contract.starts_on)
    previous_note = contract.partner_note
    contract.terms, contract.terms_hash, contract.starts_on = terms, terms_hash(terms), start
    contract.status, contract.sent_at, contract.sent_by = "sent", utcnow(), user.id
    contract.partner_note, contract.changes_requested_at = None, None
    agency = await agency_name(db, user.tenant_id)
    _tell_partner(db, contract, "Your contract was updated",
                  f"{agency} sent your contract again. Please read it once more, then sign or ask for changes.")
    await _log(db, user, contract, "partner_contract_resent", "Partner Contract Sent Again",
               starts_on=str(start), answered_note=previous_note)
    await db.commit()
    await db.refresh(contract)
    await _email(partner, agency, "updated")
    return success_with_data(
        "Contract sent again",
        f"{partner.full_name} will read the new version and sign it.",
        {"contract": contract_out(contract).model_dump(mode="json")},
    )


async def _start_partnership(db: AsyncSession, user: User, partner: Partner, starts_on: date) -> PartnerAgreement:
    """The running agreement, or a new one starting on ``starts_on``."""
    agreement = await current_agreement(db, user.tenant_id, partner.id, for_update=True)
    if is_live(agreement):
        return agreement
    check_start_date(starts_on, local_today(utcnow()), agreement)
    agreement = PartnerAgreement(
        tenant_id=user.tenant_id, partner_id=partner.id, status=PartnerAgreementStatus.active,
        starts_on=starts_on, created_by=user.id,
    )
    db.add(agreement)
    try:
        await db.flush()
    except IntegrityError:
        await db.rollback()
        raise ConflictError(title="Agreement already active", message="This partner already has an active agreement.")
    await db.refresh(agreement)
    # Cars that were waiting for this contract join the partnership now. They earn
    # from their next trip only: nothing from before the signature moves over.
    await db.execute(
        update(PartnerVehicleAssignment)
        .where(
            PartnerVehicleAssignment.tenant_id == user.tenant_id,
            PartnerVehicleAssignment.partner_id == partner.id,
            PartnerVehicleAssignment.agreement_id.is_(None),
            PartnerVehicleAssignment.unassigned_at.is_(None),
        )
        .values(agreement_id=agreement.id)
        .execution_options(synchronize_session=False)
    )
    await ActivityLogService.log(
        db=db, tenant_id=user.tenant_id, user_id=user.id, action="partner_agreement_activated",
        label="Partner Agreement Activated", target_type="partner", target_id=partner.id,
        details={"agreement_id": agreement.id, "starts_on": str(starts_on)},
    )
    return agreement


@router.post("/{partner_id}/contracts/{contract_id}/countersign")
@limiter.limit("10/minute")
async def countersign_contract(
    request: Request,
    partner_id: int,
    contract_id: int,
    payload: SignIn,
    user: User = Depends(require_partner_admin),
    db: AsyncSession = Depends(get_db),
):
    if not payload.agree:
        raise BadRequestError(title="Please confirm", message="Tick the box to confirm you agree to this contract.")
    partner = await get_partner(db, user.tenant_id, partner_id, for_update=True)
    contract = await get_contract(db, user.tenant_id, partner_id, contract_id, for_update=True)
    if contract.status != "partner_signed":
        raise BadRequestError(title="Not ready to countersign", message="The partner needs to sign this contract first.")
    check_intact(contract)
    signature = decode_signature(payload.signature)

    was_live = is_live(await current_agreement(db, user.tenant_id, partner_id))
    agreement = await _start_partnership(db, user, partner, contract.starts_on)
    contract.agency_signature_url = await store_signature(signature, user.tenant_id, f"partner_contract_{contract.id}_agency")
    contract.agency_signer_name = signer_name(user.full_name)
    contract.agency_signed_at = utcnow()
    contract.agency_signed_by = user.id
    contract.agreement_id = agreement.id
    contract.status = "signed"

    agency = await agency_name(db, user.tenant_id)
    live = "Your partnership is confirmed." if was_live else f"Your partnership starts on {agreement.starts_on:%d %b %Y}."
    _tell_partner(db, contract, "Contract signed by both sides", f"{agency} countersigned your contract. {live}")
    await _log(db, user, contract, "partner_contract_signed", "Partner Contract Signed", agreement_id=agreement.id)
    await db.commit()
    await db.refresh(contract)
    await _email(partner, agency, "signed")
    started = "The partnership is confirmed." if was_live else f"The partnership is live from {agreement.starts_on:%d %b %Y}."
    return success_with_data(
        "Contract signed",
        f"Both sides have signed. {started}",
        {"contract": contract_out(contract).model_dump(mode="json")},
    )


@router.post("/{partner_id}/contracts/{contract_id}/cancel")
@limiter.limit("10/minute")
async def cancel_contract(
    request: Request,
    partner_id: int,
    contract_id: int,
    payload: CancelIn,
    user: User = Depends(require_partner_admin),
    db: AsyncSession = Depends(get_db),
):
    await get_partner(db, user.tenant_id, partner_id)
    contract = await get_contract(db, user.tenant_id, partner_id, contract_id, for_update=True)
    if contract.status not in ("sent", "changes_requested", "partner_signed"):
        raise BadRequestError(title="Can't cancel", message="A signed contract can't be cancelled. End the agreement instead.")
    contract.status, contract.cancelled_at, contract.cancelled_by = "cancelled", utcnow(), user.id
    contract.cancel_reason = " ".join(payload.reason.split())
    agency = await agency_name(db, user.tenant_id)
    _tell_partner(db, contract, "Contract cancelled", f"{agency} cancelled the contract it sent you: {contract.cancel_reason}")
    await _log(db, user, contract, "partner_contract_cancelled", "Partner Contract Cancelled", reason=contract.cancel_reason)
    await db.commit()
    await db.refresh(contract)
    return success_with_data(
        "Contract cancelled",
        "The partner can no longer sign it. You can send a new one.",
        {"contract": contract_out(contract).model_dump(mode="json")},
    )


@router.post("/{partner_id}/contracts/paper", status_code=status.HTTP_201_CREATED)
@limiter.limit("10/minute")
async def upload_paper_contract(
    request: Request,
    partner_id: int,
    file: UploadFile = File(...),
    starts_on: Optional[date] = Form(default=None),
    user: User = Depends(require_partner_admin),
    db: AsyncSession = Depends(get_db),
):
    partner = await get_partner(db, user.tenant_id, partner_id, for_update=True)
    if await open_contract(db, user.tenant_id, partner_id):
        raise ConflictError(
            title="A digital contract is open",
            message="Cancel the digital contract you sent before uploading a paper copy.",
        )
    existing = await current_agreement(db, user.tenant_id, partner_id)
    if not is_live(existing) and starts_on is None:
        raise BadRequestError(
            title="Choose a start date",
            message="Choose the day the partnership starts. It sets the partner's monthly payday.",
            field_errors={"starts_on": "Required"},
        )
    document_url = await store_document(file, user.tenant_id)
    was_live = is_live(existing)
    agreement = await _start_partnership(db, user, partner, starts_on or existing.starts_on)
    contract = PartnerContract(
        tenant_id=user.tenant_id, partner_id=partner.id, method="paper", status="signed",
        starts_on=agreement.starts_on, document_url=document_url, agreement_id=agreement.id, created_by=user.id,
    )
    db.add(contract)
    await db.flush()
    await db.refresh(contract)
    agency = await agency_name(db, user.tenant_id)
    live = "" if was_live else f" Your partnership starts on {agreement.starts_on:%d %b %Y}."
    _tell_partner(db, contract, "Signed contract added", f"{agency} added the paper contract you both signed.{live}")
    await _log(db, user, contract, "partner_contract_paper_uploaded", "Paper Partner Contract Uploaded", agreement_id=agreement.id)
    await db.commit()
    started = "" if was_live else f" The partnership is live from {agreement.starts_on:%d %b %Y}."
    return success_with_data(
        "Signed copy saved",
        f"The paper contract is on record and {partner.full_name} can see it.{started}",
        {"contract": contract_out(contract).model_dump(mode="json")},
    )


@router.get("/{partner_id}/contracts/{contract_id}/document")
async def open_paper_contract(
    partner_id: int,
    contract_id: int,
    link: bool = Query(default=False),
    user: User = Depends(require_partner_admin),
    db: AsyncSession = Depends(get_db),
):
    contract = await get_contract(db, user.tenant_id, partner_id, contract_id)
    return stored_document_response(contract.document_url, user.tenant_id, link)


@router.get("/{partner_id}/contracts/{contract_id}/pdf")
@limiter.limit("20/minute")
async def download_contract_pdf(
    request: Request,
    partner_id: int,
    contract_id: int,
    user: User = Depends(require_partner_admin),
    db: AsyncSession = Depends(get_db),
):
    contract = await get_contract(db, user.tenant_id, partner_id, contract_id)
    pdf = await contract_pdf(contract)
    return Response(
        content=pdf,
        media_type="application/pdf",
        headers={
            "Content-Disposition": f'attachment; filename="{reference(contract)}.pdf"',
            "Cache-Control": "no-store, private",
        },
    )
