"""The agency's side of partner contracts.

- send a contract (frozen from the agency's wording, the partnership's facts
  and each car's partner rate) for the partner to read and sign;
- send it again after the partner asks for changes;
- countersign once the partner has signed: this starts the partnership, or
  confirms one that is already running;
- cancel one that isn't signed yet;
- or upload a paper copy both sides signed by hand.

A new partnership only goes live through a signed contract. After that, new
cars and new rates go into add-ons (see app/partners/addendums.py), which are
sent, signed, countersigned or uploaded on paper the same way.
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
from app.partners.addendums import apply_addendum, build_addendum_terms, pending_changes
from app.partners.clause_changes import (
    addendum_entry,
    next_version_clauses,
    start_next_version,
    unanswered,
    waiting_wording_changes,
)
from app.services._email.agency import agency_for_email
from app.partners.agency.lookups import (
    agency_name,
    current_agreement,
    get_partner,
    live_agreement,
    local_today,
    open_assignments,
)
from app.partners.contract_pdf import contract_pdf
from app.partners.contract_terms import build_terms, terms_hash
from app.partners.leases import check_months, lease_last_day, renewal_first_day
from app.partners.contracts import (
    ContractOut,
    SignIn,
    signer_name,
    check_intact,
    check_start_date,
    contract_out,
    decode_signature,
    doc_name,
    get_contract,
    is_live,
    list_contracts,
    open_contract,
    reference,
    signed_contract,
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
    # Contracts: required (1-12). Add-ons: set it to renew the lease.
    lease_months: Optional[int] = Field(default=None, ge=1, le=12)


class AddendumIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    lease_months: Optional[int] = Field(default=None, ge=1, le=12)  # renew the lease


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


async def _email(db: AsyncSession, partner: Partner, agency: str, kind: str) -> None:
    try:
        details = await agency_for_email(db, partner.tenant_id, fallback_name=agency)
        await send_partner_contract_email(partner.email, partner.full_name, details, kind)
    except Exception:  # the contract is saved; an email failure must not undo it
        logger.exception("Partner contract email failed")


async def _frozen_terms(
    db: AsyncSession, user: User, partner: Partner, starts_on: Optional[date], lease_months: Optional[int]
) -> tuple[dict, date, date]:
    """The terms to send, the start date they carry, and the lease's last day."""
    months = check_months(lease_months)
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
    # A running partnership's lease counts from today; a new one's from its start date.
    lease_from = local_today(utcnow()) if is_live(agreement) else start
    ends_on = lease_last_day(lease_from, months)
    # Every car the partner has now, including cars waiting for this contract.
    assignments = await open_assignments(db, user.tenant_id, partner.id)
    terms = await build_terms(
        db, tenant_id=user.tenant_id, partner=partner, starts_on=start, payout_day=payout_day,
        assignments=assignments, lease_months=months, ends_on=ends_on,
    )
    return terms, start, ends_on


async def _check_no_signed_contract(db: AsyncSession, user: User, partner_id: int) -> None:
    signed = await signed_contract(db, user.tenant_id, partner_id)
    if signed is not None:
        raise ConflictError(
            title="Already signed",
            message=f"This partner already signed contract {reference(signed)}. "
            "New cars and new rates go into an add-on instead.",
        )


async def _addendum_terms(
    db: AsyncSession, user: User, partner: Partner, lease_months: Optional[int] = None
) -> tuple[dict, PartnerContract]:
    """The add-on to send now (with a lease renewal if ``lease_months``), and the signed contract it changes."""
    parent = await signed_contract(db, user.tenant_id, partner.id)
    if parent is None:
        raise BadRequestError(
            title="No signed contract",
            message="Add-ons change a signed contract. Send this partner their contract first.",
        )
    new_cars, rate_changes = await pending_changes(db, user.tenant_id, partner.id)
    renewal = None
    if lease_months is not None:
        agreement = await live_agreement(db, user.tenant_id, partner.id)
        first = renewal_first_day(agreement, local_today(utcnow()))
        renewal = {
            "lease_months": check_months(lease_months),
            "old_ends_on": agreement.lease_ends_on.isoformat() if agreement.lease_ends_on else None,
            "starts_on": first.isoformat(),
            "ends_on": lease_last_day(first, lease_months).isoformat(),
        }
    wording = [addendum_entry(c) for c in await waiting_wording_changes(db, parent)]
    terms = await build_addendum_terms(
        db, tenant_id=user.tenant_id, partner=partner, parent=parent, new_cars=new_cars, rate_changes=rate_changes,
        renewal=renewal, clause_changes=wording,
    )
    return terms, parent


def _lease_fields(terms: dict) -> tuple[Optional[int], Optional[date]]:
    """(lease_months, ends_on) a contract or renewal add-on carries, from its frozen terms."""
    lease = terms.get("renewal") if terms.get("kind") == "addendum" else terms
    if not lease or not lease.get("lease_months"):
        return None, None
    return lease["lease_months"], date.fromisoformat(lease["ends_on"])


async def _link_waiting_cars(db: AsyncSession, user: User, partner_id: int, agreement_id: int) -> None:
    """Cars waiting for this contract join the partnership. Daily cars earn from their
    next trip, monthly cars from today: nothing from before the signature moves over."""
    await db.execute(
        update(PartnerVehicleAssignment)
        .where(
            PartnerVehicleAssignment.tenant_id == user.tenant_id,
            PartnerVehicleAssignment.partner_id == partner_id,
            PartnerVehicleAssignment.agreement_id.is_(None),
            PartnerVehicleAssignment.unassigned_at.is_(None),
        )
        .values(agreement_id=agreement_id, earns_from=local_today(utcnow()))
        .execution_options(synchronize_session=False)
    )


def _set_lease(agreement: PartnerAgreement, ends_on: Optional[date]) -> None:
    """A signed contract or renewal sets the lease's last day; reminders start over."""
    if ends_on is not None:
        agreement.lease_ends_on = ends_on
        agreement.lease_reminded = None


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
    lease_months: Optional[int] = Query(default=None),
    user: User = Depends(require_partner_admin),
    db: AsyncSession = Depends(get_db),
):
    partner = await get_partner(db, user.tenant_id, partner_id)
    await _check_no_signed_contract(db, user, partner_id)
    terms, start, ends_on = await _frozen_terms(db, user, partner, starts_on, lease_months)
    return {"starts_on": start.isoformat(), "ends_on": ends_on.isoformat(), "terms": terms}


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
    await _check_no_signed_contract(db, user, partner_id)
    terms, start, ends_on = await _frozen_terms(db, user, partner, payload.starts_on, payload.lease_months)
    now = utcnow()
    contract = PartnerContract(
        tenant_id=user.tenant_id, partner_id=partner.id, method="digital", status="sent", starts_on=start,
        lease_months=terms["lease_months"], ends_on=ends_on,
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
    await _email(db, partner, agency, "ready")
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
    name = doc_name(contract)
    if contract.status not in ("sent", "changes_requested"):
        raise BadRequestError(title="Can't send this again", message=f"Only a {name} the partner hasn't signed can be sent again.")
    if contract.kind == "addendum":
        renew = payload.lease_months if "lease_months" in payload.model_fields_set else contract.lease_months
        terms, parent = await _addendum_terms(db, user, partner, renew)
        if parent.id != contract.parent_id:
            raise ConflictError(title="Contract changed", message="Cancel this add-on and send a new one.")
        start = date.fromisoformat(terms["starts_on"])
    else:
        waiting = await unanswered(db, contract)
        if waiting:
            raise BadRequestError(
                title="Answer the suggestions first",
                message=f"{partner.full_name} suggested changes. Accept, decline or reply to "
                f"{'it' if waiting == 1 else f'all {waiting}'} before sending the contract again.",
            )
        terms, start, _ = await _frozen_terms(
            db, user, partner, payload.starts_on or contract.starts_on, payload.lease_months or contract.lease_months
        )
        terms["clauses"] = await next_version_clauses(db, contract, terms["clauses"])
        await start_next_version(db, contract, user.id)
    contract.lease_months, contract.ends_on = _lease_fields(terms)
    previous_note = contract.partner_note
    contract.terms, contract.terms_hash, contract.starts_on = terms, terms_hash(terms), start
    contract.status, contract.sent_at, contract.sent_by = "sent", utcnow(), user.id
    contract.partner_note, contract.changes_requested_at = None, None
    agency = await agency_name(db, user.tenant_id)
    _tell_partner(db, contract, f"Your {name} was updated",
                  f"{agency} sent your {name} again. Please read it once more, then sign or ask for changes.")
    await _log(db, user, contract, "partner_contract_resent", "Partner Contract Sent Again",
               starts_on=str(start), answered_note=previous_note, kind=contract.kind)
    await db.commit()
    await db.refresh(contract)
    await _email(db, partner, agency, "addendum_updated" if contract.kind == "addendum" else "updated")
    return success_with_data(
        f"{name.capitalize()} sent again",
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
    await _link_waiting_cars(db, user, partner.id, agreement.id)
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
    name = doc_name(contract)
    if contract.status != "partner_signed":
        raise BadRequestError(title="Not ready to countersign", message=f"The partner needs to sign this {name} first.")
    check_intact(contract)
    signature = decode_signature(payload.signature)

    if contract.kind == "addendum":
        return await _countersign_addendum(db, user, partner, contract, signature)

    was_live = is_live(await current_agreement(db, user.tenant_id, partner_id))
    agreement = await _start_partnership(db, user, partner, contract.starts_on)
    # The contract listed every car the partner has, waiting ones included.
    await _link_waiting_cars(db, user, partner.id, agreement.id)
    _set_lease(agreement, contract.ends_on)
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
    await _email(db, partner, agency, "signed")
    started = "The partnership is confirmed." if was_live else f"The partnership is live from {agreement.starts_on:%d %b %Y}."
    return success_with_data(
        "Contract signed",
        f"Both sides have signed. {started}",
        {"contract": contract_out(contract).model_dump(mode="json")},
    )


async def _countersign_addendum(
    db: AsyncSession, user: User, partner: Partner, contract: PartnerContract, signature: bytes
):
    agreement = await live_agreement(db, user.tenant_id, partner.id)
    if agreement is None:
        raise BadRequestError(title="No live partnership", message="This partnership has ended, so the add-on can't apply.")
    contract.agency_signature_url = await store_signature(signature, user.tenant_id, f"partner_contract_{contract.id}_agency")
    contract.agency_signer_name = signer_name(user.full_name)
    contract.agency_signed_at = utcnow()
    contract.agency_signed_by = user.id
    contract.agreement_id = agreement.id
    contract.status = "signed"
    await apply_addendum(db, contract, agreement, user.id)

    agency = await agency_name(db, user.tenant_id)
    _tell_partner(db, contract, "Add-on signed by both sides", f"{agency} countersigned the add-on. Its changes apply from now.")
    await _log(db, user, contract, "partner_addendum_signed", "Partner Contract Add-on Signed", agreement_id=agreement.id)
    await db.commit()
    await db.refresh(contract)
    await _email(db, partner, agency, "addendum_signed")
    return success_with_data(
        "Add-on signed",
        "Both sides have signed. New cars earn from their next trip, and new rates apply to trips that start from now.",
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
    name = doc_name(contract)
    if contract.status not in ("sent", "changes_requested", "partner_signed"):
        raise BadRequestError(title="Can't cancel", message=f"A signed {name} can't be cancelled.")
    contract.status, contract.cancelled_at, contract.cancelled_by = "cancelled", utcnow(), user.id
    contract.cancel_reason = " ".join(payload.reason.split())
    agency = await agency_name(db, user.tenant_id)
    _tell_partner(db, contract, f"{name.capitalize()} cancelled", f"{agency} cancelled the {name} it sent you: {contract.cancel_reason}")
    await _log(db, user, contract, "partner_contract_cancelled", "Partner Contract Cancelled", reason=contract.cancel_reason, kind=contract.kind)
    await db.commit()
    await db.refresh(contract)
    return success_with_data(
        f"{name.capitalize()} cancelled",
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
    lease_months: Optional[int] = Form(default=None),
    user: User = Depends(require_partner_admin),
    db: AsyncSession = Depends(get_db),
):
    months = check_months(lease_months)
    partner = await get_partner(db, user.tenant_id, partner_id, for_update=True)
    if await open_contract(db, user.tenant_id, partner_id):
        raise ConflictError(
            title="A digital contract is open",
            message="Cancel the digital contract you sent before uploading a paper copy.",
        )
    await _check_no_signed_contract(db, user, partner_id)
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
    await _link_waiting_cars(db, user, partner.id, agreement.id)
    ends_on = lease_last_day(local_today(utcnow()) if was_live else agreement.starts_on, months)
    _set_lease(agreement, ends_on)
    contract = PartnerContract(
        tenant_id=user.tenant_id, partner_id=partner.id, method="paper", status="signed",
        starts_on=agreement.starts_on, lease_months=months, ends_on=ends_on,
        document_url=document_url, agreement_id=agreement.id, created_by=user.id,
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


@router.get("/{partner_id}/addendums/preview")
async def preview_addendum(
    partner_id: int,
    lease_months: Optional[int] = Query(default=None),
    user: User = Depends(require_partner_admin),
    db: AsyncSession = Depends(get_db),
):
    """The add-on that would be sent now: new cars and rate changes waiting for the
    partner's signature, and a lease renewal when ``lease_months`` is given."""
    partner = await get_partner(db, user.tenant_id, partner_id)
    terms, _ = await _addendum_terms(db, user, partner, lease_months)
    return {"starts_on": terms["starts_on"], "terms": terms}


async def _check_addendum_can_start(db: AsyncSession, user: User, partner_id: int) -> PartnerAgreement:
    if await open_contract(db, user.tenant_id, partner_id):
        raise ConflictError(
            title="A document is already open",
            message="Finish or cancel the contract or add-on that's waiting for signatures first.",
        )
    agreement = await live_agreement(db, user.tenant_id, partner_id)
    if agreement is None:
        raise BadRequestError(title="No live partnership", message="Add-ons change a running partnership. This one isn't live.")
    return agreement


@router.post("/{partner_id}/addendums", status_code=status.HTTP_201_CREATED)
@limiter.limit("10/minute")
async def send_addendum(
    request: Request,
    partner_id: int,
    payload: Optional[AddendumIn] = None,
    user: User = Depends(require_partner_admin),
    db: AsyncSession = Depends(get_db),
):
    partner = await get_partner(db, user.tenant_id, partner_id, for_update=True)
    _check_partner_reachable(partner)
    await _check_addendum_can_start(db, user, partner_id)
    terms, parent = await _addendum_terms(db, user, partner, payload.lease_months if payload else None)
    lease_months, ends_on = _lease_fields(terms)
    now = utcnow()
    contract = PartnerContract(
        tenant_id=user.tenant_id, partner_id=partner.id, kind="addendum", parent_id=parent.id,
        lease_months=lease_months, ends_on=ends_on,
        method="digital", status="sent", starts_on=date.fromisoformat(terms["starts_on"]),
        terms=terms, terms_hash=terms_hash(terms), sent_at=now, sent_by=user.id, created_by=user.id,
    )
    db.add(contract)
    try:
        await db.flush()
    except IntegrityError:  # another admin opened one at the same moment
        await db.rollback()
        raise ConflictError(title="A document is already open", message="Finish or cancel the open one first.")
    await db.refresh(contract)
    agency = await agency_name(db, user.tenant_id)
    _tell_partner(db, contract, "An add-on is ready to sign",
                  f"{agency} sent you an add-on to your contract. Read it, then sign or ask for changes.")
    await _log(db, user, contract, "partner_addendum_sent", "Partner Contract Add-on Sent", parent=reference(parent))
    await db.commit()
    await _email(db, partner, agency, "addendum_ready")
    return success_with_data(
        "Add-on sent",
        f"{partner.full_name} can now read and sign it. The changes apply once you countersign.",
        {"contract": contract_out(contract).model_dump(mode="json")},
    )


@router.post("/{partner_id}/addendums/paper", status_code=status.HTTP_201_CREATED)
@limiter.limit("10/minute")
async def upload_paper_addendum(
    request: Request,
    partner_id: int,
    file: UploadFile = File(...),
    lease_months: Optional[int] = Form(default=None),
    user: User = Depends(require_partner_admin),
    db: AsyncSession = Depends(get_db),
):
    """A paper add-on both sides signed by hand. Records exactly the changes waiting now
    (and a lease renewal if ``lease_months``), and applies them."""
    partner = await get_partner(db, user.tenant_id, partner_id, for_update=True)
    agreement = await _check_addendum_can_start(db, user, partner_id)
    terms, parent = await _addendum_terms(db, user, partner, lease_months)
    renew_months, ends_on = _lease_fields(terms)
    document_url = await store_document(file, user.tenant_id)
    contract = PartnerContract(
        tenant_id=user.tenant_id, partner_id=partner.id, kind="addendum", parent_id=parent.id,
        lease_months=renew_months, ends_on=ends_on,
        method="paper", status="signed", starts_on=date.fromisoformat(terms["starts_on"]),
        terms=terms, terms_hash=terms_hash(terms), document_url=document_url,
        agreement_id=agreement.id, created_by=user.id,
    )
    db.add(contract)
    await db.flush()
    await db.refresh(contract)
    await apply_addendum(db, contract, agreement, user.id)
    agency = await agency_name(db, user.tenant_id)
    _tell_partner(db, contract, "Signed add-on added", f"{agency} added the paper add-on you both signed. Its changes apply from now.")
    await _log(db, user, contract, "partner_addendum_paper_uploaded", "Paper Contract Add-on Uploaded", agreement_id=agreement.id)
    await db.commit()
    return success_with_data(
        "Signed add-on saved",
        f"The paper add-on is on record and {partner.full_name} can see it. Its changes apply from now.",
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
