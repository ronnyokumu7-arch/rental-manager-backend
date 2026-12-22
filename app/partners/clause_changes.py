"""Suggested changes to a contract's wording, shared by the agency and the partner portal.

Either side can suggest editing, adding or removing a section (see
``PartnerContractChange``):

- Before signing: the partner suggests changes instead of signing; the agency
  accepts, declines (saying why) or replies with its own wording, and can change
  wording for this one partner itself. Sending the contract again makes a new
  version carrying every accepted change. Signing is the final yes.
- After signing: suggestions on the signed contract. Accepted ones wait for the
  next add-on and apply once both sides sign it, like new cars and rates.

Sections are found by ``ref``: the standard clause's key, ``t<id>`` for the
agency's own sections, ``p<id>`` for sections added through a change. Contracts
sent before refs existed get ``#<n>`` (their position).
"""
from datetime import datetime
from typing import Iterable, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import BadRequestError, NotFoundError
from app.partners.contract_terms import MAX_CLAUSES, MAX_CONTENT, MAX_TITLE
from app.partners.contracts import reference
from app.partners.models import PartnerContract, PartnerContractChange, PartnerContractVersion

MAX_PER_REQUEST = 20
MAX_OPEN = 40
# New sections go before these closing sections when the contract has them.
CLOSING_REFS = ("changes", "signing")

Action = Literal["edit", "add", "remove"]


class ChangeIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Action
    clause_ref: Optional[str] = Field(default=None, max_length=60)
    title: Optional[str] = Field(default=None, max_length=MAX_TITLE)
    content: Optional[str] = Field(default=None, max_length=MAX_CONTENT)
    reason: Optional[str] = Field(default=None, max_length=1000)


class ChangeOut(BaseModel):
    """A suggested change as both sides see it. Holds no client data."""

    id: int
    contract_id: int
    contract_reference: str
    proposed_by: str
    action: str
    clause_ref: Optional[str] = None
    old_title: Optional[str] = None
    old_content: Optional[str] = None
    new_title: Optional[str] = None
    new_content: Optional[str] = None
    reason: Optional[str] = None
    round: int
    status: str
    answer: Optional[str] = None
    answered_at: Optional[datetime] = None
    replaced_by_id: Optional[int] = None
    applied_version: Optional[int] = None
    applied_in_reference: Optional[str] = None
    # After signing: accepted, waiting for the next add-on.
    waiting_for_addendum: bool = False
    created_at: datetime


class VersionOut(BaseModel):
    version: int
    terms: dict
    sent_at: Optional[datetime] = None


def change_out(change: PartnerContractChange, contract: PartnerContract) -> ChangeOut:
    return ChangeOut(
        id=change.id,
        contract_id=change.contract_id,
        contract_reference=reference(contract),
        proposed_by=change.proposed_by,
        action=change.action,
        clause_ref=change.clause_ref,
        old_title=change.old_title,
        old_content=change.old_content,
        new_title=change.new_title,
        new_content=change.new_content,
        reason=change.reason,
        round=change.round,
        status=change.status,
        answer=change.answer,
        answered_at=change.answered_at,
        replaced_by_id=change.replaced_by_id,
        applied_version=change.applied_version,
        applied_in_reference=f"PC-{change.applied_in_id:05d}" if change.applied_in_id else None,
        waiting_for_addendum=contract.status == "signed" and is_waiting(change),
        created_at=change.created_at,
    )


def is_waiting(change: PartnerContractChange) -> bool:
    """Accepted, but in no version the partner received and no signed add-on yet."""
    return change.status == "accepted" and change.applied_version is None and change.applied_in_id is None


def _clean(text: Optional[str]) -> str:
    return (text or "").strip()


def _one_line(text: Optional[str]) -> Optional[str]:
    cleaned = " ".join((text or "").split())
    return cleaned or None


# ── Sections and their refs ───────────────────────────────────────────────────

def with_refs(clauses: Iterable[dict]) -> list[dict]:
    """Every section with a ref; older contracts get their position."""
    return [
        {"ref": c.get("ref") or f"#{i}", "title": c["title"], "content": c["content"]}
        for i, c in enumerate(clauses, start=1)
    ]


def _find(clauses: list[dict], ref: Optional[str], old_title: Optional[str] = None) -> Optional[int]:
    for i, c in enumerate(clauses):
        if c["ref"] == ref:
            return i
    if old_title:  # wording rebuilt since (e.g. a contract sent before refs existed)
        for i, c in enumerate(clauses):
            if c["title"] == old_title:
                return i
    return None


def apply_changes(clauses: list[dict], changes: Iterable[PartnerContractChange]) -> list[dict]:
    """``clauses`` with ``changes`` applied in order. A change whose section is gone is skipped."""
    result = [dict(c) for c in with_refs(clauses)]
    for change in changes:
        if change.action == "add":
            at = next((i for i, c in enumerate(result) if c["ref"] in CLOSING_REFS), len(result))
            result.insert(at, {"ref": f"p{change.id}", "title": change.new_title, "content": change.new_content})
            continue
        at = _find(result, change.clause_ref, change.old_title)
        if at is None:
            continue
        if change.action == "remove":
            result.pop(at)
        else:
            result[at] = {"ref": result[at]["ref"], "title": change.new_title, "content": change.new_content}
    return result[:MAX_CLAUSES]


def build_change(
    payload: ChangeIn, clauses: list[dict], *, contract: PartnerContract, proposed_by: str, user_id: Optional[int]
) -> PartnerContractChange:
    """A new change checked against the wording it is suggested on."""
    title, content, reason = _one_line(payload.title), _clean(payload.content), _clean(payload.reason) or None
    target = None
    if payload.action != "add":
        at = _find(clauses, payload.clause_ref)
        if at is None:
            raise BadRequestError(
                title="Section not found",
                message="That section isn't in the contract any more. Reload the page and try again.",
            )
        target = clauses[at]
    if payload.action != "remove" and (not title or not content):
        raise BadRequestError(
            title="Add the wording",
            message="Give the section a title and its wording.",
            field_errors={"title": "Required" if not title else "", "content": "Required" if not content else ""},
        )
    if payload.action == "edit" and (title, content) == (target["title"], target["content"]):
        raise BadRequestError(title="Nothing changed", message="The new wording is the same as the old one.")
    return PartnerContractChange(
        tenant_id=contract.tenant_id,
        partner_id=contract.partner_id,
        contract_id=contract.id,
        proposed_by=proposed_by,
        action=payload.action,
        clause_ref=target["ref"] if target else None,
        old_title=target["title"] if target else None,
        old_content=target["content"] if target else None,
        new_title=title if payload.action != "remove" else None,
        new_content=content if payload.action != "remove" else None,
        reason=reason,
        round=contract.version or 1,
        status="open" if proposed_by == "partner" else "accepted",
        created_by=user_id,
    )


# ── Reading ──────────────────────────────────────────────────────────────────

async def list_changes(db: AsyncSession, contract: PartnerContract) -> list[PartnerContractChange]:
    return list(
        (
            await db.execute(
                select(PartnerContractChange)
                .where(
                    PartnerContractChange.tenant_id == contract.tenant_id,
                    PartnerContractChange.contract_id == contract.id,
                )
                .order_by(PartnerContractChange.id)
            )
        ).scalars().all()
    )


async def get_change(
    db: AsyncSession, contract: PartnerContract, change_id: int, *, for_update: bool = False
) -> PartnerContractChange:
    stmt = select(PartnerContractChange).where(
        PartnerContractChange.id == change_id,
        PartnerContractChange.tenant_id == contract.tenant_id,
        PartnerContractChange.contract_id == contract.id,
    )
    if for_update:
        stmt = stmt.with_for_update()
    change = (await db.execute(stmt)).scalar_one_or_none()
    if change is None:
        raise NotFoundError(title="Change not found", message="This suggested change doesn't exist.")
    return change


async def list_versions(db: AsyncSession, contract: PartnerContract) -> list[PartnerContractVersion]:
    return list(
        (
            await db.execute(
                select(PartnerContractVersion)
                .where(
                    PartnerContractVersion.tenant_id == contract.tenant_id,
                    PartnerContractVersion.contract_id == contract.id,
                )
                .order_by(PartnerContractVersion.version)
            )
        ).scalars().all()
    )


def _accepted(changes: Iterable[PartnerContractChange]) -> list[PartnerContractChange]:
    return [c for c in changes if c.status == "accepted"]


def signed_wording(contract: PartnerContract, changes: list[PartnerContractChange]) -> list[dict]:
    """A signed contract's wording today: as signed, plus changes from signed add-ons."""
    applied = sorted((c for c in changes if c.applied_in_id is not None), key=lambda c: (c.applied_in_id, c.id))
    return apply_changes((contract.terms or {}).get("clauses", []), applied)


def working_wording(contract: PartnerContract, changes: list[PartnerContractChange], *, side: str) -> list[dict]:
    """The wording a new suggestion is checked against.

    The partner suggests on what they read: the sent version, or the signed
    wording today. The agency also sees its accepted changes not sent yet.
    """
    if contract.status == "signed":
        base = signed_wording(contract, changes)
        if side == "partner":
            return base
        return apply_changes(base, [c for c in changes if is_waiting(c)])
    base = with_refs((contract.terms or {}).get("clauses", []))
    if side == "partner":
        return base
    return apply_changes(base, [c for c in changes if is_waiting(c)])


def check_room(changes: list[PartnerContractChange], adding: int) -> None:
    if adding > MAX_PER_REQUEST:
        raise BadRequestError(title="Too many changes", message=f"Send at most {MAX_PER_REQUEST} changes at a time.")
    if sum(1 for c in changes if c.status == "open") + adding > MAX_OPEN:
        raise BadRequestError(
            title="Too many open suggestions",
            message="There are already many suggestions waiting for an answer. Wait for those first.",
        )


# ── Sending a contract again ─────────────────────────────────────────────────

async def unanswered(db: AsyncSession, contract: PartnerContract) -> int:
    return sum(1 for c in await list_changes(db, contract) if c.status == "open")


async def next_version_clauses(db: AsyncSession, contract: PartnerContract, clauses: list[dict]) -> list[dict]:
    """The freshly built wording with every accepted change of this contract applied."""
    return apply_changes(clauses, _accepted(await list_changes(db, contract)))


async def start_next_version(db: AsyncSession, contract: PartnerContract, user_id: int) -> None:
    """Keep the version the partner read, and mark this round's accepted changes as sent.
    Call before the contract's terms are replaced."""
    db.add(PartnerContractVersion(
        tenant_id=contract.tenant_id, partner_id=contract.partner_id, contract_id=contract.id,
        version=contract.version or 1, terms=contract.terms, terms_hash=contract.terms_hash,
        sent_at=contract.sent_at, sent_by=contract.sent_by, created_by=user_id,
    ))
    contract.version = (contract.version or 1) + 1
    for change in await list_changes(db, contract):
        if change.status == "accepted" and change.applied_version is None:
            change.applied_version = contract.version


# ── After signing: add-ons ───────────────────────────────────────────────────

async def waiting_wording_changes(db: AsyncSession, parent: PartnerContract) -> list[PartnerContractChange]:
    """Accepted changes to a signed contract that neither the signed text nor an add-on carries yet."""
    return [c for c in await list_changes(db, parent) if is_waiting(c)]


def addendum_entry(change: PartnerContractChange) -> dict:
    """How an add-on lists a wording change, old next to new."""
    return {
        "change_id": change.id,
        "action": change.action,
        "clause_ref": change.clause_ref,
        "old_title": change.old_title,
        "old_content": change.old_content,
        "new_title": change.new_title,
        "new_content": change.new_content,
    }


def addendum_clause_text(entries: list[dict]) -> list[dict]:
    """The add-on's own sections spelling out each wording change, so the signed text says it all."""
    sections = []
    for e in entries:
        if e["action"] == "add":
            sections.append({"title": f"New section: {e['new_title']}", "content": e["new_content"]})
        elif e["action"] == "remove":
            sections.append({
                "title": f"Section removed: {e['old_title']}",
                "content": f"The section \u201c{e['old_title']}\u201d no longer applies.",
            })
        else:
            sections.append({
                "title": f"Section changed: {e['old_title']}",
                "content": f"It now reads:\n{e['new_title']}\n{e['new_content']}",
            })
    return sections


async def mark_applied(db: AsyncSession, addendum: PartnerContract) -> None:
    """A signed add-on's wording changes now apply to its contract."""
    ids = [e["change_id"] for e in (addendum.terms or {}).get("clause_changes", [])]
    if not ids:
        return
    rows = (
        await db.execute(
            select(PartnerContractChange)
            .where(
                PartnerContractChange.tenant_id == addendum.tenant_id,
                PartnerContractChange.contract_id == addendum.parent_id,
                PartnerContractChange.id.in_(ids),
                PartnerContractChange.applied_in_id.is_(None),
            )
            .with_for_update()
        )
    ).scalars().all()
    for change in rows:
        change.applied_in_id = addendum.id
    await db.flush()


async def in_open_addendum(db: AsyncSession, change: PartnerContractChange) -> Optional[PartnerContract]:
    """The add-on waiting for signatures that lists this change, if any."""
    rows = (
        await db.execute(
            select(PartnerContract).where(
                PartnerContract.tenant_id == change.tenant_id,
                PartnerContract.parent_id == change.contract_id,
                PartnerContract.kind == "addendum",
                PartnerContract.status.in_(("sent", "changes_requested", "partner_signed")),
            )
        )
    ).scalars().all()
    for addendum in rows:
        if any(e.get("change_id") == change.id for e in (addendum.terms or {}).get("clause_changes", [])):
            return addendum
    return None
