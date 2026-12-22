"""The partner reads their contract, then signs it or asks for changes.

Runs in the partner's RLS session. The database only lets a partner move their
own sent contract to signed or changes-requested, and never lets the wording
change once they have signed (partner_contracts_partner_guard, _freeze).
"""
import logging
from typing import Optional

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import BadRequestError
from app.core.limiter import limiter
from app.db.database import get_db
from app.models.notifications import NotificationPriority, NotificationType
from app.models.tenants import Tenant
from app.partners.clause_changes import (
    MAX_PER_REQUEST,
    ChangeIn,
    build_change,
    check_room,
    list_changes,
    working_wording,
)
from app.partners.contract_pdf import contract_pdf
from app.partners.contracts import (
    ContractOut,
    SignIn,
    signer_name,
    check_intact,
    client_ip,
    contract_out,
    decode_signature,
    doc_name,
    get_contract,
    list_contracts,
    reference,
    store_signature,
    stored_document_response,
)
from app.partners.dependencies import get_current_partner
from app.partners.models import Partner, PartnerContract
from app.partners.security import utcnow
from app.services.notification import NotificationService

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/partner/contracts", tags=["partner-portal"])


class ChangesIn(BaseModel):
    """A note, suggested wording changes, or both."""

    model_config = ConfigDict(extra="forbid")
    note: Optional[str] = Field(default=None, max_length=1000)
    changes: list[ChangeIn] = Field(default_factory=list, max_length=MAX_PER_REQUEST)


async def _tell_agency(db: AsyncSession, partner: Partner, contract: PartnerContract, title: str, message: str, action: str) -> None:
    owner_id = (await db.execute(select(Tenant.owner_id).where(Tenant.id == partner.tenant_id))).scalar_one_or_none()
    if owner_id is None:
        return
    await NotificationService.create(
        db=db, tenant_id=partner.tenant_id, user_ids=owner_id,
        type=NotificationType.contract, priority=NotificationPriority.high,
        title=title, message=message, action_url=f"/dashboard/partners/{partner.id}/contract/{contract.id}",
        payload={"partner_id": partner.id, "contract_id": contract.id, "action_label": action},
    )


@router.get("", response_model=list[ContractOut])
async def read_contracts(partner: Partner = Depends(get_current_partner), db: AsyncSession = Depends(get_db)):
    return [contract_out(c) for c in await list_contracts(db, partner.tenant_id, partner.id)]


@router.get("/{contract_id}", response_model=ContractOut)
async def read_contract(contract_id: int, partner: Partner = Depends(get_current_partner), db: AsyncSession = Depends(get_db)):
    return contract_out(await get_contract(db, partner.tenant_id, partner.id, contract_id))


@router.post("/{contract_id}/sign", response_model=ContractOut)
@limiter.limit("10/minute")
async def sign_contract(
    request: Request,
    contract_id: int,
    payload: SignIn,
    partner: Partner = Depends(get_current_partner),
    db: AsyncSession = Depends(get_db),
):
    if not payload.agree:
        raise BadRequestError(title="Please confirm", message="Tick the box to confirm you have read and agree to this contract.")
    contract = await get_contract(db, partner.tenant_id, partner.id, contract_id, for_update=True)
    if contract.status != "sent":
        raise BadRequestError(title="Nothing to sign", message=f"This {doc_name(contract)} isn't waiting for your signature.")
    check_intact(contract)
    signature = decode_signature(payload.signature)
    contract.partner_signature_url = await store_signature(signature, partner.tenant_id, f"partner_contract_{contract.id}_partner")
    contract.partner_signer_name = signer_name(partner.full_name)
    contract.partner_signed_at = utcnow()
    contract.partner_sign_ip = client_ip(request)
    contract.status = "partner_signed"
    await _tell_agency(
        db, partner, contract,
        f"{partner.full_name} signed their {doc_name(contract)}",
        f"{partner.full_name} signed {doc_name(contract)} {reference(contract)}. "
        + ("Countersign it to make its changes apply." if contract.kind == "addendum" else "Countersign it to confirm the partnership."),
        "Countersign",
    )
    await db.commit()
    await db.refresh(contract)
    return contract_out(contract)


@router.post("/{contract_id}/request-changes", response_model=ContractOut)
@limiter.limit("10/minute")
async def request_changes(
    request: Request,
    contract_id: int,
    payload: ChangesIn,
    partner: Partner = Depends(get_current_partner),
    db: AsyncSession = Depends(get_db),
):
    contract = await get_contract(db, partner.tenant_id, partner.id, contract_id, for_update=True)
    if contract.status != "sent":
        raise BadRequestError(title="Can't ask now", message="You can only ask for changes before you sign.")
    note = " ".join((payload.note or "").split())
    if payload.changes and (contract.kind != "contract" or contract.method != "digital"):
        raise BadRequestError(
            title="Write a note instead",
            message="Suggest wording changes on your contract. For an add-on, tell your agency what should change.",
        )
    if not payload.changes and len(note) < 5:
        raise BadRequestError(
            title="Tell us what should change",
            message="Write a short note, or suggest a change to the wording.",
            field_errors={"note": "At least 5 characters"},
        )
    count = len(payload.changes)
    if count:
        existing = await list_changes(db, contract)
        check_room(existing, count)
        wording = working_wording(contract, existing, side="partner")
        for item in payload.changes:
            db.add(build_change(item, wording, contract=contract, proposed_by="partner", user_id=None))
        await db.flush()  # saved while the contract is still out for signature (the database checks this)
    summary = f"{count} wording {'change' if count == 1 else 'changes'} suggested"
    contract.partner_note = note or (summary + ".")
    contract.changes_requested_at, contract.status = utcnow(), "changes_requested"
    told = f"{partner.full_name} suggested {count} wording {'change' if count == 1 else 'changes'}" if count else ""
    if note:
        told = f"{told}. They wrote: {note}" if told else f"{partner.full_name} wrote: {note}"
    await _tell_agency(
        db, partner, contract,
        f"{partner.full_name} asked for changes to their {doc_name(contract)}",
        told,
        "Review",
    )
    await db.commit()
    await db.refresh(contract)
    return contract_out(contract)


@router.get("/{contract_id}/document")
async def open_paper_contract(
    contract_id: int,
    link: bool = Query(default=False),
    partner: Partner = Depends(get_current_partner),
    db: AsyncSession = Depends(get_db),
):
    contract = await get_contract(db, partner.tenant_id, partner.id, contract_id)
    return stored_document_response(contract.document_url, partner.tenant_id, link)


@router.get("/{contract_id}/pdf")
@limiter.limit("20/minute")
async def download_contract_pdf(
    request: Request,
    contract_id: int,
    partner: Partner = Depends(get_current_partner),
    db: AsyncSession = Depends(get_db),
):
    contract = await get_contract(db, partner.tenant_id, partner.id, contract_id)
    pdf = await contract_pdf(contract)
    return Response(
        content=pdf,
        media_type="application/pdf",
        headers={
            "Content-Disposition": f'attachment; filename="{reference(contract)}.pdf"',
            "Cache-Control": "no-store, private",
        },
    )
