"""Hourly job: record each finished partner earning day in the ledger:
trip days of daily-rate cars, and car days of monthly-rate cars (app.partners.monthly).

Statements already show unrecorded finished days live (app.partners.statements),
so partners are never short-changed while this job waits. Recording a day makes
it a permanent money row: the agency can correct it only with a visible
reversal, never by editing.

Safe to run any number of times, on any number of instances: a day is keyed by
(trip_id, day_index) and the database refuses a second copy.

Descriptions are shown to partners: car plate and trip day only, never anything
about the client.
"""
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Iterable, Optional

from sqlalchemy import or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.database import AsyncSessionLocal, set_system_rls_context
from app.models.vehicles import Vehicle
from app.partners.earnings import DAILY_RATE_TYPE, PLATFORM_TZ, EarningBlock, earning_blocks
from app.partners.end_reasons import is_fault_end
from app.partners.models import PartnerLedgerEntry, PartnerLedgerEntryType, PartnerTrip
from app.partners.monthly import describe_day as describe_monthly_day, earning_days
from app.partners.monthly_queries import monthly_cars, personal_days
from app.partners.security import utcnow

logger = logging.getLogger(__name__)

# Trips that ended longer ago than this are fully recorded already. Statements
# still compute anything unrecorded live, so nothing is lost if the job was down.
RECENTLY_ENDED = timedelta(days=35)


@dataclass(frozen=True)
class TripToRecord:
    trip_id: int
    tenant_id: int
    partner_id: int
    vehicle_id: Optional[int]
    plate: Optional[str]
    started_at: datetime
    ended_at: Optional[datetime]
    rate: Decimal
    end_reason: Optional[str]
    scheduled_return_at: Optional[datetime] = None


def days_to_record(trip: TripToRecord, recorded_days: set[int], now: datetime) -> list[EarningBlock]:
    """Finished blocks of ``trip`` that have no ledger row yet. Pure.

    A late trip's extra days wait until the car is returned: staff then say when
    it really came back, and a recorded day is never taken away."""
    if trip.ended_at is None and trip.scheduled_return_at is not None:
        now = min(now, trip.scheduled_return_at)
    blocks = earning_blocks(
        trip.started_at, trip.ended_at, now, ended_for_fault=is_fault_end(trip.end_reason)
    )
    return [b for b in blocks if b.cleared and b.index not in recorded_days]


def describe_day(index: int, plate: Optional[str]) -> str:
    return f"Day {index} of trip · {plate}" if plate else f"Day {index} of trip"


def ledger_rows(trip: TripToRecord, blocks: Iterable[EarningBlock]) -> list[dict]:
    return [
        dict(
            tenant_id=trip.tenant_id,
            partner_id=trip.partner_id,
            vehicle_id=trip.vehicle_id,
            trip_id=trip.trip_id,
            entry_type=PartnerLedgerEntryType.earning,
            amount=trip.rate,
            day_index=block.index,
            period_date=block.local_date,
            description=describe_day(block.index, trip.plate),
        )
        for block in blocks
    ]


async def record_partner_earnings(db: AsyncSession, now: datetime) -> int:
    """Insert every finished, unrecorded earning day. Flushes, never commits."""
    rows = (
        await db.execute(
            select(
                PartnerTrip.id,
                PartnerTrip.tenant_id,
                PartnerTrip.partner_id,
                PartnerTrip.vehicle_id,
                Vehicle.plate_number,
                PartnerTrip.started_at,
                PartnerTrip.ended_at,
                PartnerTrip.rate,
                PartnerTrip.end_reason,
                PartnerTrip.scheduled_return_at,
            )
            .outerjoin(Vehicle, Vehicle.id == PartnerTrip.vehicle_id)
            .where(
                PartnerTrip.rate_type == DAILY_RATE_TYPE,
                PartnerTrip.rate > 0,
                or_(PartnerTrip.ended_at.is_(None), PartnerTrip.ended_at >= now - RECENTLY_ENDED),
            )
        )
    ).all()
    if not rows:
        return 0

    trips = [TripToRecord(*row) for row in rows]
    recorded: dict[int, set[int]] = {}
    for trip_id, day_index in (
        await db.execute(
            select(PartnerLedgerEntry.trip_id, PartnerLedgerEntry.day_index).where(
                PartnerLedgerEntry.trip_id.in_([t.trip_id for t in trips]),
                PartnerLedgerEntry.day_index.is_not(None),
            )
        )
    ).all():
        recorded.setdefault(trip_id, set()).add(day_index)

    new_rows = [
        row
        for trip in trips
        for row in ledger_rows(trip, days_to_record(trip, recorded.get(trip.trip_id, set()), now))
    ]
    if not new_rows:
        return 0

    result = await db.execute(
        insert(PartnerLedgerEntry)
        .values(new_rows)
        .on_conflict_do_nothing(constraint="uq_partner_ledger_trip_day")
    )
    await db.flush()
    return result.rowcount or 0


async def record_monthly_earnings(db: AsyncSession, now: datetime) -> int:
    """Insert every finished, unrecorded monthly-rate day (and personal-use charge)
    of the last weeks. Flushes, never commits."""
    today = now.astimezone(PLATFORM_TZ).date()
    since = today - RECENTLY_ENDED
    cars = await monthly_cars(db, since=since)
    if not cars:
        return 0
    off = await personal_days(db, {(partner_id, car.vehicle_id) for car, _, partner_id, _ in cars})
    recorded = {
        (assignment_id, day, kind)
        for assignment_id, day, kind in (
            await db.execute(
                select(
                    PartnerLedgerEntry.assignment_id, PartnerLedgerEntry.period_date, PartnerLedgerEntry.entry_type
                ).where(
                    PartnerLedgerEntry.assignment_id.in_([car.assignment_id for car, *_ in cars]),
                    PartnerLedgerEntry.period_date >= since,
                )
            )
        ).all()
    }
    earning, deduction = PartnerLedgerEntryType.earning, PartnerLedgerEntryType.deduction
    rows = []
    for car, tenant_id, partner_id, plate in cars:
        for day in earning_days(car, today, off.get((partner_id, car.vehicle_id), ())):
            if not day.cleared or day.on < since:
                continue
            for kind, amount in ((earning, day.amount), (deduction, day.charge)):
                if amount > 0 and (car.assignment_id, day.on, kind) not in recorded:
                    rows.append(dict(
                        tenant_id=tenant_id,
                        partner_id=partner_id,
                        vehicle_id=car.vehicle_id,
                        assignment_id=car.assignment_id,
                        entry_type=kind,
                        amount=amount,
                        period_date=day.on,
                        description=describe_monthly_day(day.on, plate, personal=kind == deduction),
                    ))
    if not rows:
        return 0
    result = await db.execute(
        insert(PartnerLedgerEntry)
        .values(rows)
        .on_conflict_do_nothing(
            index_elements=["assignment_id", "period_date", "entry_type"],
            index_where=PartnerLedgerEntry.assignment_id.is_not(None),
        )
    )
    await db.flush()
    return result.rowcount or 0


async def run_record_partner_earnings() -> None:
    """Scheduler entry point (hourly)."""
    async with AsyncSessionLocal() as db:
        try:
            await set_system_rls_context(db)
            now = utcnow()
            recorded = await record_partner_earnings(db, now)
            recorded += await record_monthly_earnings(db, now)
            await db.commit()
            if recorded:
                logger.info(f"✅ Recorded {recorded} partner earning day(s).")
        except Exception as e:
            await db.rollback()
            logger.error(f"❌ Recording partner earnings failed: {e}", exc_info=True)
