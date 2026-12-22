"""The partner's view of wording changes: what was suggested and answered, earlier
versions, today's wording, and suggesting changes to a signed contract.

Runs in the partner's RLS session: a partner reads only their own contracts'
changes and versions, and may only add fresh suggestions (the database refuses
anything else).
"""
from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import BadRequestError
from app.core.limiter import limiter
from app.db.database import get_db
from app.partners.clause_changes import (
    MAX_PER_REQUEST,
    ChangeIn,
    ChangeOut,
    VersionOut,
    build_change,
    change_out,
    check_room,
    list_changes,
    list_versions,
    signed_wording,
    with_refs,
    working_wording,
)
from app.partners.contracts import get_contract, reference, signed_contract
from app.partners.dependencies import get_current_partner
from app.partners.models import Partner
from app.partners.portal.contract_routes import _tell_agency

router = APIRouter(prefix="/partner/contracts", tags=["partner-portal"])


class SuggestIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    changes: list[ChangeIn] = Field(..., min_length=1, max_length=MAX_PER_REQUEST)


class WordingOut(BaseModel):
    """The sections as they read today, each with the ref suggestions point at."""

    clauses: list[dict]
    changed_since_signing: bool = False


@router.get("/{contract_id}/changes", response_model=list[ChangeOut])
async def read_changes(contract_id: int, partner: Partner = Depends(get_current_partner), db: AsyncSession = Depends(get_db)):
    contract = await get_contract(db, partner.tenant_id, partner.id, contract_id)
    return [change_out(c, contract) for c in await list_changes(db, contract)]


@router.get("/{contract_id}/versions", response_model=list[VersionOut])
async def read_versions(contract_id: int, partner: Partner = Depends(get_current_partner), db: AsyncSession = Depends(get_db)):
    contract = await get_contract(db, partner.tenant_id, partner.id, contract_id)
    return [VersionOut(version=v.version, terms=v.terms, sent_at=v.sent_at) for v in await list_versions(db, contract)]


@router.get("/{contract_id}/wording", response_model=WordingOut)
async def read_wording(contract_id: int, partner: Partner = Depends(get_current_partner), db: AsyncSession = Depends(get_db)):
    contract = await get_contract(db, partner.tenant_id, partner.id, contract_id)
    if contract.status == "signed" and contract.kind == "contract":
        changes = await list_changes(db, contract)
        return WordingOut(
            clauses=signed_wording(contract, changes),
            changed_since_signing=any(c.applied_in_id for c in changes),
        )
    return WordingOut(clauses=with_refs((contract.terms or {}).get("clauses", [])))


@router.post("/{contract_id}/suggestions", response_model=list[ChangeOut])
@limiter.limit("10/minute")
async def suggest_changes(
    request: Request,
    contract_id: int,
    payload: SuggestIn,
    partner: Partner = Depends(get_current_partner),
    db: AsyncSession = Depends(get_db),
):
    """Suggest wording changes to a signed contract. Accepted ones come back in an add-on to sign."""
    contract = await get_contract(db, partner.tenant_id, partner.id, contract_id, for_update=True)
    live = await signed_contract(db, partner.tenant_id, partner.id)
    if live is None or live.id != contract.id:
        raise BadRequestError(
            title="Can't suggest changes here",
            message="Suggest changes on your signed contract for the partnership that's running now.",
        )
    if contract.method != "digital" or not contract.terms:
        raise BadRequestError(
            title="Signed on paper",
            message="This contract was signed on paper, so its wording isn't stored here. Talk to your agency instead.",
        )
    existing = await list_changes(db, contract)
    check_room(existing, len(payload.changes))
    wording = working_wording(contract, existing, side="partner")
    added = [build_change(item, wording, contract=contract, proposed_by="partner", user_id=None) for item in payload.changes]
    db.add_all(added)
    await db.flush()
    count = len(added)
    await _tell_agency(
        db, partner, contract,
        f"{partner.full_name} suggested changes to their contract",
        f"{partner.full_name} suggested {count} wording {'change' if count == 1 else 'changes'} to signed contract "
        f"{reference(contract)}. Accepted changes go into the next add-on.",
        "Review",
    )
    await db.commit()
    for change in added:
        await db.refresh(change)
    return [change_out(c, contract) for c in added]
