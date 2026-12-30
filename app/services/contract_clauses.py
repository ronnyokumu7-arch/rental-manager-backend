"""The clause wording a contract shows, frozen when the client signs.

A contract's clauses are the agency's Business Policies merged with Rental Garage's
default wording (business_policy.get_effective_policy_document). Both can change:
the agency edits a clause, or a release changes a default. A signed contract must
keep the exact wording the client signed, so signing saves it on the contract
(contracts.signed_clauses), and a kept older version keeps its own
(contract_versions.signed_clauses).

    {"from": "signing" | "release" | "before-change", "at": ISO time, "document": {...}}

- "signing": saved the moment the client signed.
- "release": contracts signed before this existed, saved with the wording in force
  when it was released (migration a8c4e6f0b2d5): the best record there is.
- "before-change": a signed contract that still had none (e.g. signed during a
  deploy) is saved just before anything could change it: the agency changing a
  clause (protect_signed), or the contract sent back for new dates (for_version).

Unsigned contracts always show the live wording. The figures in the clauses
(deposit, excess) are filled in separately (contract_terms), from their own frozen copy.
"""
from __future__ import annotations

import copy
from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import String, cast, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.contract_versions import ContractVersion
from app.models.contracts import Contract, ContractStatus
from app.services.business_policy import get_effective_policy_document


def _record(document: dict, source: str) -> dict:
    return {"from": source, "at": datetime.now(timezone.utc).isoformat(), "document": document}


def frozen(record: Optional[dict]) -> Optional[dict]:
    """The saved wording in a signed_clauses record, or None."""
    if isinstance(record, dict) and isinstance(record.get("document"), dict):
        return copy.deepcopy(record["document"])
    return None


async def for_contract(db: AsyncSession, contract: Contract) -> dict:
    """The wording this contract shows: as signed, else the agency's wording now."""
    return frozen(getattr(contract, "signed_clauses", None)) or await get_effective_policy_document(
        db, contract.tenant_id
    )


async def freeze(db: AsyncSession, contract: Contract, source: str = "signing") -> None:
    """Call when the client signs: the wording as it is at this moment."""
    contract.signed_clauses = _record(await get_effective_policy_document(db, contract.tenant_id), source)


def _none(column):
    """No saved wording: SQL NULL, or a JSON null written before none_as_null."""
    return or_(column.is_(None), cast(column, String) == "null")


async def protect_signed(db: AsyncSession, tenant_id: int) -> int:
    """Before an agency changes its clauses: save today's wording on any signed
    contract or kept version that has none yet. Returns how many were saved."""
    contracts = (
        await db.execute(
            select(Contract).where(
                Contract.tenant_id == tenant_id,
                _none(Contract.signed_clauses),
                or_(Contract.signed_by_client.is_(True), Contract.status == ContractStatus.signed),
            )
        )
    ).scalars().all()
    versions = (
        await db.execute(
            select(ContractVersion).where(
                ContractVersion.tenant_id == tenant_id, _none(ContractVersion.signed_clauses)
            )
        )
    ).scalars().all()
    if not contracts and not versions:
        return 0
    document = await get_effective_policy_document(db, tenant_id)
    for row in [*contracts, *versions]:
        row.signed_clauses = _record(copy.deepcopy(document), "before-change")
    await db.flush()
    return len(contracts) + len(versions)


async def for_version(db: AsyncSession, contract: Contract) -> dict:
    """The record a kept (retired) version takes: the contract's own, else today's
    wording, saved before the contract goes back for signing."""
    record = getattr(contract, "signed_clauses", None)
    if frozen(record) is not None:
        return copy.deepcopy(record)
    return _record(await get_effective_policy_document(db, contract.tenant_id), "before-change")
