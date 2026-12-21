"""Reading a partner's ledger, shared by the agency screens and the partner portal.

Callers pass the tenant and partner explicitly; RLS confines the rows again
underneath (an agency user sees its own agency, a partner sees only itself).
Filters match the statement: an entry belongs to the cycle its period_date
falls in, and a reversal shares its original's type, car and period_date.
"""
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import BadRequestError
from app.models.vehicles import Vehicle
from app.partners.models import PartnerLedgerEntry, PartnerLedgerEntryType, PartnerTrip


@dataclass(frozen=True)
class LedgerFilter:
    limit: int = 100
    before_id: Optional[int] = None
    entry_type: Optional[str] = None
    vehicle_id: Optional[int] = None
    period_from: Optional[date] = None  # first day included
    period_to: Optional[date] = None  # first day NOT included

    def validate(self) -> "LedgerFilter":
        if self.period_from is not None and self.period_to is not None and self.period_to <= self.period_from:
            raise BadRequestError(title="Invalid Period", message="The period must end after it starts.")
        return self


@dataclass(frozen=True)
class LedgerRow:
    entry: PartnerLedgerEntry
    reversed: bool
    trip_destination: Optional[str]


def _scoped(tenant_id: int, partner_id: int):
    return (PartnerLedgerEntry.tenant_id == tenant_id, PartnerLedgerEntry.partner_id == partner_id)


async def ledger_rows(db: AsyncSession, tenant_id: int, partner_id: int, f: LedgerFilter) -> list[LedgerRow]:
    """Newest first, one page."""
    stmt = select(PartnerLedgerEntry).where(*_scoped(tenant_id, partner_id))
    if f.before_id is not None:
        stmt = stmt.where(PartnerLedgerEntry.id < f.before_id)
    if f.entry_type is not None:
        stmt = stmt.where(PartnerLedgerEntry.entry_type == PartnerLedgerEntryType(f.entry_type))
    if f.vehicle_id is not None:
        stmt = stmt.where(PartnerLedgerEntry.vehicle_id == f.vehicle_id)
    if f.period_from is not None:
        stmt = stmt.where(PartnerLedgerEntry.period_date >= f.period_from)
    if f.period_to is not None:
        stmt = stmt.where(PartnerLedgerEntry.period_date < f.period_to)
    entries = (await db.execute(stmt.order_by(PartnerLedgerEntry.id.desc()).limit(f.limit))).scalars().all()
    if not entries:
        return []

    reversed_ids = set(
        (
            await db.execute(
                select(PartnerLedgerEntry.reverses_entry_id).where(
                    *_scoped(tenant_id, partner_id),
                    PartnerLedgerEntry.reverses_entry_id.in_([e.id for e in entries]),
                )
            )
        ).scalars()
    )
    trip_ids = {e.trip_id for e in entries if e.trip_id is not None}
    destinations: dict[int, Optional[str]] = {}
    if trip_ids:
        destinations = dict(
            (
                await db.execute(
                    select(PartnerTrip.id, PartnerTrip.destination).where(
                        PartnerTrip.tenant_id == tenant_id,
                        PartnerTrip.partner_id == partner_id,
                        PartnerTrip.id.in_(trip_ids),
                    )
                )
            ).all()
        )
    return [
        LedgerRow(e, e.id in reversed_ids, destinations.get(e.trip_id) if e.trip_id is not None else None)
        for e in entries
    ]


async def ledger_vehicles(db: AsyncSession, tenant_id: int, partner_id: int) -> list[tuple[int, str]]:
    """(id, plate) of every car on the ledger that this session can see, by plate."""
    rows = await db.execute(
        select(Vehicle.id, Vehicle.plate_number)
        .where(
            Vehicle.tenant_id == tenant_id,
            Vehicle.id.in_(
                select(PartnerLedgerEntry.vehicle_id).where(
                    *_scoped(tenant_id, partner_id), PartnerLedgerEntry.vehicle_id.is_not(None)
                )
            ),
        )
        .order_by(Vehicle.plate_number)
    )
    return [(r.id, r.plate_number) for r in rows.all()]


async def kept_earnings(
    db: AsyncSession, tenant_id: int, partner_id: int, *, trip_ids=None, vehicle_ids=None,
    period_from: Optional[date] = None, period_to: Optional[date] = None,
) -> list[tuple[Optional[int], Optional[int], Decimal]]:
    """(trip_id, vehicle_id, amount) of earnings that haven't been reversed."""
    reversed_ids = select(PartnerLedgerEntry.reverses_entry_id).where(
        *_scoped(tenant_id, partner_id), PartnerLedgerEntry.reverses_entry_id.is_not(None)
    )
    stmt = select(PartnerLedgerEntry.trip_id, PartnerLedgerEntry.vehicle_id, PartnerLedgerEntry.amount).where(
        *_scoped(tenant_id, partner_id),
        PartnerLedgerEntry.entry_type == PartnerLedgerEntryType.earning,
        PartnerLedgerEntry.reverses_entry_id.is_(None),
        PartnerLedgerEntry.id.not_in(reversed_ids),
    )
    if trip_ids is not None:
        stmt = stmt.where(PartnerLedgerEntry.trip_id.in_(trip_ids))
    if vehicle_ids is not None:
        stmt = stmt.where(PartnerLedgerEntry.vehicle_id.in_(vehicle_ids))
    if period_from is not None:
        stmt = stmt.where(PartnerLedgerEntry.period_date >= period_from)
    if period_to is not None:
        stmt = stmt.where(PartnerLedgerEntry.period_date < period_to)
    return [(r.trip_id, r.vehicle_id, r.amount) for r in (await db.execute(stmt)).all()]
