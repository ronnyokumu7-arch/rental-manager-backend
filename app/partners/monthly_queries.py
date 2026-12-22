"""Loading monthly-rate cars for statements and the earnings job (maths in app.partners.monthly)."""
from __future__ import annotations

from collections import defaultdict
from datetime import date, timedelta
from typing import Optional

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.vehicles import Vehicle
from app.partners.earnings import PLATFORM_TZ
from app.partners.models import PartnerAgreement, PartnerTimeOff, PartnerVehicleAssignment
from app.partners.monthly import MONTHLY_RATE_TYPE, MonthlyCar, MonthlyDay, earning_days


def _local_day(moment) -> date:
    return moment.astimezone(PLATFORM_TZ).date()


async def monthly_cars(
    db: AsyncSession, *, since: date, tenant_id: Optional[int] = None, agreement_id: Optional[int] = None
) -> list[tuple[MonthlyCar, int, int, Optional[str]]]:
    """(car, tenant_id, partner_id, plate) for monthly-rate assignments in a signed
    partnership that were still with the agency on or after ``since``."""
    stmt = (
        select(PartnerVehicleAssignment, PartnerAgreement, Vehicle.plate_number)
        .join(PartnerAgreement, PartnerAgreement.id == PartnerVehicleAssignment.agreement_id)
        .outerjoin(Vehicle, Vehicle.id == PartnerVehicleAssignment.vehicle_id)
        .where(
            PartnerVehicleAssignment.rate_type == MONTHLY_RATE_TYPE,
            or_(PartnerAgreement.ended_on.is_(None), PartnerAgreement.ended_on >= since),
        )
    )
    if tenant_id is not None:
        stmt = stmt.where(PartnerVehicleAssignment.tenant_id == tenant_id)
    if agreement_id is not None:
        stmt = stmt.where(PartnerVehicleAssignment.agreement_id == agreement_id)
    result = []
    for a, g, plate in (await db.execute(stmt)).all():
        last_day = _local_day(a.unassigned_at) - timedelta(days=1) if a.unassigned_at else None
        if last_day is not None and last_day < since:
            continue
        car = MonthlyCar(
            assignment_id=a.id,
            vehicle_id=a.vehicle_id,
            monthly_rate=a.daily_rate,
            earns_from=a.earns_from,
            last_day=last_day,
            agreement_starts_on=g.starts_on,
            payout_day=g.payout_day,
            agreement_ended_on=g.ended_on,
            lease_ends_on=g.lease_ends_on,
            personal_rate=a.personal_rate,
        )
        result.append((car, a.tenant_id, a.partner_id, plate))
    return result


async def personal_days(db: AsyncSession, keys: set[tuple[int, int]]) -> dict[tuple[int, int], set[date]]:
    """Approved personal-use days per (partner_id, vehicle_id): charged on a monthly rate."""
    days: dict[tuple[int, int], set[date]] = defaultdict(set)
    if not keys:
        return days
    rows = (
        await db.execute(
            select(PartnerTimeOff).where(
                PartnerTimeOff.kind == "personal",
                PartnerTimeOff.status == "approved",
                PartnerTimeOff.partner_id.in_({p for p, _ in keys}),
                PartnerTimeOff.vehicle_id.in_({v for _, v in keys}),
            )
        )
    ).scalars().all()
    for row in rows:
        key = (row.partner_id, row.vehicle_id)
        if key not in keys:
            continue
        day = row.starts_on
        while day <= row.ends_on:
            days[key].add(day)
            day += timedelta(days=1)
    return days


async def partner_monthly_days(db: AsyncSession, agreement: PartnerAgreement, today: date) -> list[MonthlyDay]:
    """Every monthly-rate day the partnership's cars have earned, for statements."""
    cars = await monthly_cars(db, since=agreement.starts_on, tenant_id=agreement.tenant_id, agreement_id=agreement.id)
    off = await personal_days(db, {(partner_id, car.vehicle_id) for car, _, partner_id, _ in cars})
    result: list[MonthlyDay] = []
    for car, _, partner_id, _ in cars:
        result.extend(earning_days(car, today, off.get((partner_id, car.vehicle_id), ())))
    return result
