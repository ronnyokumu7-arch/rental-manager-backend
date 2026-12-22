"""The agency's side of wording changes.

On a contract out for signature (sent, or the partner asked for changes):
- answer each of the partner's suggestions: accept, decline (saying why), or
  reply with the agency's own wording;
- change wording for this one partner (its template stays as it is);
- undo an answer or its own change until the contract is sent again.
Sending the contract again (contracts.resend_contract) makes the next version.

On the signed contract of the running partnership the same answers apply;
accepted changes wait for the next add-on (contracts.send_addendum).
"""
from typing import Literal, Optional

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import BadRequestError
from app.core.limiter import limiter
from app.db.database import get_db
from app.models.users import User
from app.partners.agency.contracts import _log, _tell_partner
from app.partners.agency.deps import require_partner_admin
from app.partners.agency.lookups import agency_name, get_partner
from app.partners.clause_changes import (
    ChangeIn,
    ChangeOut,
    VersionOut,
    build_change,
    change_out,
    get_change,
    in_open_addendum,
    list_changes,
    list_versions,
    working_wording,
)
from app.partners.contracts import get_contract, reference, signed_contract
from app.partners.models import PartnerContract, PartnerContractChange
from app.partners.security import utcnow
from app.schemas.standard_response import success_with_data

router = APIRouter(prefix="/partners")


class AgencyChangeIn(ChangeIn):
    replaces_id: Optional[int] = None  # reply to this partner suggestion with this wording


class AnswerIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    decision: Literal["accept", "decline"]
    answer: Optional[str] = Field(default=None, max_length=1000)


class AgencyWordingOut(BaseModel):
    """The wording as it will read: the next version, or (signed) after the next add-on."""

    clauses: list[dict]
    version: int
    signed: bool


async def _contract(db: AsyncSession, user: User, partner_id: int, contract_id: int) -> PartnerContract:
    await get_partner(db, user.tenant_id, partner_id)
    return await get_contract(db, user.tenant_id, partner_id, contract_id, for_update=True)


async def _check_open_to_changes(db: AsyncSession, user: User, contract: PartnerContract) -> None:
    if contract.kind != "contract" or contract.method != "digital" or not contract.terms:
        raise BadRequestError(
            title="Wording can't change here",
            message="Only a contract signed in Rental Garage has wording you can change. Add-ons and paper copies don't.",
        )
    if contract.status in ("sent", "changes_requested"):
        return
    if contract.status == "signed":
        live = await signed_contract(db, user.tenant_id, contract.partner_id)
        if live is not None and live.id == contract.id:
            return
        raise BadRequestError(title="Partnership not running", message="This contract no longer backs a running partnership.")
    raise BadRequestError(
        title="Wording can't change now",
        message="The partner has signed this version. Countersign it, or cancel it and send a new one.",
    )


def _check_this_round(contract: PartnerContract, change: PartnerContractChange) -> None:
    if contract.status != "signed" and change.round != (contract.version or 1):
        raise BadRequestError(
            title="Answered in an earlier version",
            message="This was settled in an earlier version of the contract. Suggest a new change instead.",
        )


def _answer_text(text: Optional[str]) -> Optional[str]:
    cleaned = " ".join((text or "").split())
    return cleaned or None


async def _tell_partner_if_signed(db: AsyncSession, user: User, contract: PartnerContract, message: str) -> None:
    """After signing there is no new version to send, so the partner hears about answers straight away."""
    if contract.status == "signed":
        agency = await agency_name(db, user.tenant_id)
        _tell_partner(db, contract, "Your contract suggestions were answered", f"{agency} {message}")


def _result(title: str, message: str, change: PartnerContractChange, contract: PartnerContract):
    return success_with_data(title, message, {"change": change_out(change, contract).model_dump(mode="json")})


@router.get("/{partner_id}/contracts/{contract_id}/changes", response_model=list[ChangeOut])
async def read_changes(
    partner_id: int, contract_id: int, user: User = Depends(require_partner_admin), db: AsyncSession = Depends(get_db)
):
    await get_partner(db, user.tenant_id, partner_id)
    contract = await get_contract(db, user.tenant_id, partner_id, contract_id)
    return [change_out(c, contract) for c in await list_changes(db, contract)]


@router.get("/{partner_id}/contracts/{contract_id}/versions", response_model=list[VersionOut])
async def read_versions(
    partner_id: int, contract_id: int, user: User = Depends(require_partner_admin), db: AsyncSession = Depends(get_db)
):
    await get_partner(db, user.tenant_id, partner_id)
    contract = await get_contract(db, user.tenant_id, partner_id, contract_id)
    return [VersionOut(version=v.version, terms=v.terms, sent_at=v.sent_at) for v in await list_versions(db, contract)]


@router.get("/{partner_id}/contracts/{contract_id}/wording", response_model=AgencyWordingOut)
async def read_wording(
    partner_id: int, contract_id: int, user: User = Depends(require_partner_admin), db: AsyncSession = Depends(get_db)
):
    await get_partner(db, user.tenant_id, partner_id)
    contract = await get_contract(db, user.tenant_id, partner_id, contract_id)
    changes = await list_changes(db, contract)
    return AgencyWordingOut(
        clauses=working_wording(contract, changes, side="agency"),
        version=contract.version or 1,
        signed=contract.status == "signed",
    )


@router.post("/{partner_id}/contracts/{contract_id}/changes")
@limiter.limit("30/minute")
async def add_own_change(
    request: Request,
    partner_id: int,
    contract_id: int,
    payload: AgencyChangeIn,
    user: User = Depends(require_partner_admin),
    db: AsyncSession = Depends(get_db),
):
    """The agency's own wording for this partner: a fresh change, or a reply to a suggestion."""
    contract = await _contract(db, user, partner_id, contract_id)
    await _check_open_to_changes(db, user, contract)
    changes = await list_changes(db, contract)
    target = None
    if payload.replaces_id is not None:
        target = next((c for c in changes if c.id == payload.replaces_id), None)
        if target is None or target.proposed_by != "partner" or target.status != "open":
            raise BadRequestError(title="Already answered", message="That suggestion has already been answered.")
    wording = working_wording(contract, changes, side="agency")
    if target is not None and target.action != "add" and payload.clause_ref is None:
        payload = payload.model_copy(update={"clause_ref": target.clause_ref})
    item = ChangeIn(**payload.model_dump(exclude={"replaces_id"}))
    change = build_change(item, wording, contract=contract, proposed_by="agency", user_id=user.id)
    db.add(change)
    await db.flush()
    if target is not None:
        target.status, target.replaced_by_id = "countered", change.id
        target.answer = change.reason
        target.answered_by, target.answered_at = user.id, utcnow()
    await _log(db, user, contract, "partner_contract_wording_changed", "Partner Contract Wording Changed",
               change_id=change.id, action_taken=change.action, replies_to=payload.replaces_id)
    await _tell_partner_if_signed(
        db, user, contract,
        "replied to your suggestion with its own wording." if target is not None
        else f"suggested a change to contract {reference(contract)}. It comes to you in an add-on to sign.",
    )
    await db.commit()
    await db.refresh(change)
    signed = contract.status == "signed"
    return _result(
        "Wording saved",
        "It goes into the next add-on for the partner to sign." if signed
        else "It goes into the next version you send.",
        change, contract,
    )


@router.post("/{partner_id}/contracts/{contract_id}/changes/{change_id}/answer")
@limiter.limit("30/minute")
async def answer_change(
    request: Request,
    partner_id: int,
    contract_id: int,
    change_id: int,
    payload: AnswerIn,
    user: User = Depends(require_partner_admin),
    db: AsyncSession = Depends(get_db),
):
    contract = await _contract(db, user, partner_id, contract_id)
    await _check_open_to_changes(db, user, contract)
    change = await get_change(db, contract, change_id, for_update=True)
    if change.proposed_by != "partner" or change.status != "open":
        raise BadRequestError(title="Already answered", message="This suggestion has already been answered.")
    answer = _answer_text(payload.answer)
    if payload.decision == "decline" and (answer is None or len(answer) < 3):
        raise BadRequestError(
            title="Say why",
            message="Tell the partner briefly why you're declining. They'll see it.",
            field_errors={"answer": "Required"},
        )
    if payload.decision == "accept":
        wording = working_wording(contract, await list_changes(db, contract), side="agency")
        if change.action != "add" and not any(c["ref"] == change.clause_ref for c in wording):
            raise BadRequestError(
                title="Section changed",
                message="That section has changed or gone since this was suggested. Reply with your own wording instead.",
            )
    change.status = "accepted" if payload.decision == "accept" else "declined"
    change.answer, change.answered_by, change.answered_at = answer, user.id, utcnow()
    await _log(db, user, contract, f"partner_contract_change_{change.status}", f"Partner Contract Change {change.status.title()}",
               change_id=change.id)
    await _tell_partner_if_signed(
        db, user, contract,
        "accepted your suggestion. It comes to you in an add-on to sign." if change.status == "accepted"
        else f"declined your suggestion: {answer}",
    )
    await db.commit()
    await db.refresh(change)
    signed = contract.status == "signed"
    if change.status == "accepted":
        message = "It goes into the next add-on for the partner to sign." if signed else "It goes into the next version you send."
    else:
        message = "The partner will see your reason."
    return _result("Suggestion accepted" if change.status == "accepted" else "Suggestion declined", message, change, contract)


@router.post("/{partner_id}/contracts/{contract_id}/changes/{change_id}/undo")
@limiter.limit("30/minute")
async def undo_change(
    request: Request,
    partner_id: int,
    contract_id: int,
    change_id: int,
    user: User = Depends(require_partner_admin),
    db: AsyncSession = Depends(get_db),
):
    """Take back an answer or the agency's own change, before it is sent or signed."""
    contract = await _contract(db, user, partner_id, contract_id)
    await _check_open_to_changes(db, user, contract)
    change = await get_change(db, contract, change_id, for_update=True)
    _check_this_round(contract, change)
    if change.applied_version is not None or change.applied_in_id is not None:
        raise BadRequestError(title="Already sent", message="This change is already in a version the partner received.")
    addendum = await in_open_addendum(db, change)
    if addendum is not None:
        raise BadRequestError(
            title="Waiting for signatures",
            message=f"This change is in add-on {reference(addendum)}. Cancel that add-on first.",
        )
    if change.status == "countered":
        raise BadRequestError(title="Undo your reply", message="You replied with your own wording. Undo that reply instead.")
    if change.status in ("open", "withdrawn"):
        raise BadRequestError(title="Nothing to undo", message="This change has no answer to take back.")

    if change.proposed_by == "agency":
        change.status = "withdrawn"
        replied = next((c for c in await list_changes(db, contract) if c.replaced_by_id == change.id), None)
        if replied is not None:
            await db.flush()  # the reply is withdrawn before the suggestion it answered reopens
            replied.status, replied.replaced_by_id = "open", None
            replied.answer = replied.answered_by = replied.answered_at = None
    else:
        change.status = "open"
        change.answer = change.answered_by = change.answered_at = None
    await _log(db, user, contract, "partner_contract_change_undone", "Partner Contract Change Undone", change_id=change.id)
    await db.commit()
    await db.refresh(change)
    return _result("Undone", "You can answer it again.", change, contract)

