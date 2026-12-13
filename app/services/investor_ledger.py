import calendar
import math
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Optional
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.db.database import AsyncSessionLocal, set_system_rls_context
from app.models.bookings import Booking, BookingStatus
from app.models.investor_contracts import InvestorContract, InvestorContractStatus
from app.models.investor_ledger import (
    InvestorLedgerEntry,
    InvestorLedgerStatus,
    InvestorLedgerType,
)

PLATFORM_TZ = ZoneInfo("Africa/Nairobi")


def add_months(source: date, months: int) -> date:
    month = source.month - 1 + months
    year = source.year + month // 12
    month = month % 12 + 1
    return date(year, month, min(source.day, calendar.monthrange(year, month)[1]))


def monthly_contract_anchor_date(
    start_at: datetime,
    investor_signed_at: Optional[datetime],
    agency_signed_at: Optional[datetime],
) -> date:
    signed_at = max(
        (value for value in (investor_signed_at, agency_signed_at) if value is not None),
        default=None,
    )
    effective_at = signed_at or start_at
    return effective_at.astimezone(PLATFORM_TZ).date()


def daily_periods(
    start_at: datetime,
    scheduled_end_at: datetime,
    billable_days: Optional[int],
    actual_return_at: Optional[datetime],
    status: BookingStatus,
    through: date,
) -> list[date]:
    if status not in (BookingStatus.active, BookingStatus.completed):
        return []

    start_date = start_at.astimezone(PLATFORM_TZ).date()
    scheduled_end = scheduled_end_at.astimezone(PLATFORM_TZ)
    duration_days = billable_days or max(
        1, math.ceil((scheduled_end - start_at.astimezone(PLATFORM_TZ)).total_seconds() / 86400)
    )
    if actual_return_at:
        actual_days = max(
            1,
            math.ceil(
                (
                    actual_return_at.astimezone(PLATFORM_TZ)
                    - start_at.astimezone(PLATFORM_TZ)
                ).total_seconds()
                / 86400
            ),
        )
        duration_days = min(duration_days, actual_days)

    last_date = start_date + timedelta(days=duration_days - 1)
    if status == BookingStatus.active:
        last_date = min(last_date, through)
    return [
        start_date + timedelta(days=offset)
        for offset in range((last_date - start_date).days + 1)
        if start_date + timedelta(days=offset) <= through
    ]


def monthly_periods(
    anchor_date: date,
    duration_months: Optional[int],
    through: date,
) -> list[date]:
    if not duration_months:
        return []
    periods: list[date] = []
    for month_index in range(duration_months):
        period_start = add_months(anchor_date, month_index)
        period_end = add_months(anchor_date, month_index + 1)
        if period_end > through:
            break
        periods.append(period_start)
    return periods


def next_monthly_earning_date(
    anchor_date: date,
    duration_months: Optional[int],
    through: date,
) -> Optional[date]:
    if not duration_months:
        return None
    return next(
        (
            add_months(anchor_date, month_index)
            for month_index in range(1, duration_months + 1)
            if add_months(anchor_date, month_index) >= through
        ),
        None,
    )


def daily_booking_rate(booking: Booking) -> Optional[Decimal]:
    vehicle = booking.vehicle
    if not vehicle or vehicle.owner_id is None:
        return None

    if (
        booking.investor_lease_rate_type != "daily"
        or booking.investor_lease_rate is None
    ):
        return None
    return Decimal(booking.investor_lease_rate)


async def accrue_investor_earnings(
    db: AsyncSession,
    through: Optional[date] = None,
    tenant_id: Optional[int] = None,
    investor_id: Optional[int] = None,
) -> int:
    """Create missing daily booking and signed monthly-contract earning rows."""
    through = through or (datetime.now(PLATFORM_TZ).date() - timedelta(days=1))
    booking_filters = [
        Booking.status.in_((BookingStatus.active, BookingStatus.completed)),
    ]
    if tenant_id is not None:
        booking_filters.append(Booking.tenant_id == tenant_id)
    if investor_id is not None:
        booking_filters.append(Booking.vehicle.has(owner_id=investor_id))

    bookings_result = await db.execute(
        select(Booking)
        .join(Booking.vehicle)
        .options(selectinload(Booking.vehicle))
        .where(*booking_filters)
        .order_by(Booking.created_at.asc())
    )
    bookings = bookings_result.scalars().all()
    created = 0

    for booking in bookings:
        vehicle = booking.vehicle
        rate = daily_booking_rate(booking)
        if rate is None:
            continue

        periods = daily_periods(
            booking.start_date,
            booking.end_date,
            booking.billable_days,
            booking.actual_return_at,
            booking.status,
            through,
        )
        for period_start in periods:
            result = await db.execute(
                insert(InvestorLedgerEntry)
                .values(
                    tenant_id=booking.tenant_id,
                    investor_id=vehicle.owner_id,
                    vehicle_id=vehicle.id,
                    booking_id=booking.id,
                    transaction_type=InvestorLedgerType.revenue_share,
                    amount=rate,
                    currency_code="KES",
                    status=InvestorLedgerStatus.cleared,
                    description=f"Daily investor earnings for booking {booking.booking_number}",
                    period_start=period_start,
                )
                .on_conflict_do_nothing()
            )
            created += result.rowcount or 0

    contract_filters = [InvestorContract.status == InvestorContractStatus.signed]
    if tenant_id is not None:
        contract_filters.append(InvestorContract.tenant_id == tenant_id)
    if investor_id is not None:
        contract_filters.append(InvestorContract.vehicle.has(owner_id=investor_id))

    contracts_result = await db.execute(
        select(InvestorContract)
        .options(selectinload(InvestorContract.vehicle), selectinload(InvestorContract.booking))
        .where(*contract_filters)
        .order_by(InvestorContract.created_at.desc())
    )
    contracts = contracts_result.scalars().all()
    for contract in contracts:
        if contract.lease_rate_type == "monthly":
            anchor_date = monthly_contract_anchor_date(
                contract.start_date,
                contract.investor_signed_at,
                contract.agency_signed_at,
            )
            periods = monthly_periods(
                anchor_date,
                contract.duration_months,
                through,
            )
            description = f"Monthly investor earnings for contract {contract.contract_number}"
        else:
            continue

        investor_id = contract.vehicle.owner_id if contract.vehicle else None
        if not investor_id:
            continue

        for period_start in periods:
            result = await db.execute(
                insert(InvestorLedgerEntry)
                .values(
                    tenant_id=contract.tenant_id,
                    investor_id=investor_id,
                    vehicle_id=contract.vehicle_id,
                    booking_id=None,
                    contract_id=contract.id,
                    transaction_type=InvestorLedgerType.revenue_share,
                    amount=contract.lease_rate,
                    currency_code="KES",
                    status=InvestorLedgerStatus.cleared,
                    description=description,
                    period_start=period_start,
                )
                .on_conflict_do_nothing()
            )
            created += result.rowcount or 0

    if created:
        await db.commit()
    return created


async def run_investor_earnings_accrual() -> int:
    async with AsyncSessionLocal() as db:
        await set_system_rls_context(db)
        return await accrue_investor_earnings(db)
