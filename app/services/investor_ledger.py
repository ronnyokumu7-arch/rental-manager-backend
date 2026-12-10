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
    start_date: date,
    end_date: date,
    duration_months: Optional[int],
    signed_at: Optional[datetime],
    through: date,
) -> list[date]:
    if not duration_months:
        return []
    signed_date = signed_at.astimezone(PLATFORM_TZ).date() if signed_at else start_date
    periods: list[date] = []
    for month_index in range(duration_months):
        period_start = add_months(start_date, month_index)
        period_end = add_months(start_date, month_index + 1)
        if period_end > through:
            break
        if period_end <= end_date and period_end >= signed_date:
            periods.append(period_start)
    return periods


async def accrue_investor_earnings(
    db: AsyncSession, through: Optional[date] = None
) -> int:
    """Create missing daily and monthly earning rows; unique keys make retries safe."""
    through = through or (datetime.now(PLATFORM_TZ).date() - timedelta(days=1))
    contracts_result = await db.execute(
        select(InvestorContract)
        .options(selectinload(InvestorContract.vehicle), selectinload(InvestorContract.booking))
        .where(InvestorContract.status == InvestorContractStatus.signed)
        .order_by(InvestorContract.created_at.desc())
    )
    contracts = contracts_result.scalars().all()
    created = 0

    for contract in contracts:
        if contract.lease_rate_type == "daily":
            booking = contract.booking
            if not booking:
                continue
            periods = daily_periods(
                booking.start_date,
                booking.end_date,
                booking.billable_days,
                booking.actual_return_at,
                booking.status,
                through,
            )
            description = f"Daily investor earnings for booking {booking.booking_number}"
        elif contract.lease_rate_type == "monthly":
            signed_at = max(
                (
                    value
                    for value in (contract.investor_signed_at, contract.agency_signed_at)
                    if value is not None
                ),
                default=None,
            )
            periods = monthly_periods(
                contract.start_date.astimezone(PLATFORM_TZ).date(),
                contract.end_date.astimezone(PLATFORM_TZ).date(),
                contract.duration_months,
                signed_at,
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
                    booking_id=contract.booking_id if contract.lease_rate_type == "daily" else None,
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
