from datetime import datetime
from decimal import Decimal
from typing import Optional
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.errors import AuthorizationError, BadRequestError, NotFoundError
from app.core.limiter import limiter
from app.db.database import get_db
from app.dependencies.auth import get_current_user
from app.models.investor_contracts import InvestorContract, InvestorContractStatus
from app.models.investor_ledger import (
    InvestorLedgerEntry,
    InvestorLedgerStatus,
    InvestorLedgerType,
)
from app.models.users import User, UserRole
from app.models.vehicles import Vehicle, VehicleStatus
from app.schemas.investor_ledger import (
    InvestorLedgerEntryOut,
    InvestorLedgerResponse,
    InvestorLedgerSummary,
    InvestorLedgerTransactionCreate,
)
from app.services.investor_ledger import (
    accrue_investor_earnings,
    monthly_contract_anchor_date,
    next_monthly_earning_date,
)

router = APIRouter(prefix="/investor-ledger", tags=["Investor Ledger"])
PLATFORM_TZ = ZoneInfo("Africa/Nairobi")


async def _resolve_investor(
    db: AsyncSession,
    current_user: User,
    investor_id: Optional[int],
) -> User:
    if current_user.role == UserRole.investor:
        if investor_id is not None and investor_id != current_user.id:
            raise AuthorizationError(title="Access Denied", message="You can only view your own ledger.")
        return current_user
    if current_user.role != UserRole.tenant_admin or investor_id is None:
        raise AuthorizationError(
            title="Permission Denied",
            message="Only tenant admins can view an investor ledger.",
        )
    investor = (
        await db.execute(
            select(User).where(
                User.id == investor_id,
                User.tenant_id == current_user.tenant_id,
                User.role == UserRole.investor,
            )
        )
    ).scalars().first()
    if not investor:
        raise NotFoundError(title="Investor Not Found", message="Investor not found.")
    return investor


@router.get("/", response_model=InvestorLedgerResponse)
@limiter.limit("60/minute")
async def get_investor_ledger(
    request: Request,
    investor_id: Optional[int] = Query(None),
    page: int = Query(1, ge=1),
    page_size: int = Query(100, ge=1, le=200),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    investor = await _resolve_investor(db, current_user, investor_id)
    today = datetime.now(PLATFORM_TZ).date()
    current_month_start = today.replace(day=1)

    # Keep the ledger read-after-write consistent even when the optional
    # scheduler is disabled. The daily accrual job intentionally runs for the
    # prior day, but a dashboard read should include an active rental's current
    # period so a newly started investor vehicle does not appear to earn zero.
    await accrue_investor_earnings(
        db,
        through=today,
        tenant_id=investor.tenant_id,
        investor_id=investor.id,
    )

    base = select(InvestorLedgerEntry).where(
        InvestorLedgerEntry.tenant_id == investor.tenant_id,
        InvestorLedgerEntry.investor_id == investor.id,
    )
    total = (
        await db.execute(
            select(func.count()).select_from(base.subquery())
        )
    ).scalar_one()
    rows = (
        await db.execute(
            base.options(selectinload(InvestorLedgerEntry.vehicle))
            .order_by(InvestorLedgerEntry.created_at.desc(), InvestorLedgerEntry.id.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
    ).scalars().all()
    entries = [
        InvestorLedgerEntryOut(
            id=row.id,
            vehicle_id=row.vehicle_id,
            vehicle_plate=row.vehicle.plate_number if row.vehicle else None,
            transaction_type=row.transaction_type,
            amount=row.amount,
            currency_code=row.currency_code,
            status=row.status,
            description=row.description,
            period_start=row.period_start,
            created_at=row.created_at,
        )
        for row in rows
    ]

    totals = (
        await db.execute(
            select(
                func.coalesce(
                    func.sum(
                        case(
                            (InvestorLedgerEntry.transaction_type == InvestorLedgerType.revenue_share,
                             InvestorLedgerEntry.amount),
                            else_=0,
                        )
                    ),
                    0,
                ),
                func.coalesce(
                    func.sum(
                        case(
                            (InvestorLedgerEntry.transaction_type == InvestorLedgerType.maintenance_deduction,
                             InvestorLedgerEntry.amount),
                            else_=0,
                        )
                    ),
                    0,
                ),
                func.coalesce(
                    func.sum(
                        case(
                            (InvestorLedgerEntry.transaction_type == InvestorLedgerType.payout,
                             InvestorLedgerEntry.amount),
                            else_=0,
                        )
                    ),
                    0,
                ),
                func.coalesce(
                    func.sum(
                        case(
                            (
                                (InvestorLedgerEntry.transaction_type == InvestorLedgerType.revenue_share)
                                & (InvestorLedgerEntry.period_start >= current_month_start),
                                InvestorLedgerEntry.amount,
                            ),
                            else_=0,
                        )
                    ),
                    0,
                ),
            ).where(
                InvestorLedgerEntry.tenant_id == investor.tenant_id,
                InvestorLedgerEntry.investor_id == investor.id,
            )
        )
    ).one()
    earnings, deductions, paid, this_month = (Decimal(value) for value in totals)
    monthly_contracts = (
        await db.execute(
            select(
                InvestorContract.start_date,
                InvestorContract.duration_months,
                InvestorContract.investor_signed_at,
                InvestorContract.agency_signed_at,
            )
            .join(Vehicle, Vehicle.id == InvestorContract.vehicle_id)
            .where(
                InvestorContract.tenant_id == investor.tenant_id,
                InvestorContract.status == InvestorContractStatus.signed,
                InvestorContract.lease_rate_type == "monthly",
                InvestorContract.duration_months.is_not(None),
                Vehicle.owner_id == investor.id,
            )
        )
    ).all()
    next_earnings_dates = []
    for contract_start, duration_months, investor_signed_at, agency_signed_at in monthly_contracts:
        anchor_date = monthly_contract_anchor_date(
            contract_start,
            investor_signed_at,
            agency_signed_at,
        )
        next_date = next_monthly_earning_date(anchor_date, duration_months, today)
        if next_date is not None:
            next_earnings_dates.append(next_date)
    next_earnings_date = min(next_earnings_dates, default=None)

    last_payout = (
        await db.execute(
            select(InvestorLedgerEntry)
            .where(
                InvestorLedgerEntry.tenant_id == investor.tenant_id,
                InvestorLedgerEntry.investor_id == investor.id,
                InvestorLedgerEntry.transaction_type == InvestorLedgerType.payout,
            )
            .order_by(InvestorLedgerEntry.created_at.desc())
            .limit(1)
        )
    ).scalars().first()
    vehicle_count = (
        await db.execute(
            select(func.count(Vehicle.id)).where(
                Vehicle.tenant_id == investor.tenant_id, Vehicle.owner_id == investor.id
            )
        )
    ).scalar_one()
    active_leases = (
        await db.execute(
            select(func.count(Vehicle.id)).where(
                Vehicle.tenant_id == investor.tenant_id,
                Vehicle.owner_id == investor.id,
                Vehicle.status == VehicleStatus.rented,
            )
        )
    ).scalar_one()

    return InvestorLedgerResponse(
        entries=entries,
        total=total,
        summary=InvestorLedgerSummary(
            total_earnings=earnings,
            this_month=this_month,
            next_earnings_date=next_earnings_date,
            total_deductions=deductions,
            total_paid=paid,
            pending_payout=max(Decimal("0"), earnings - deductions - paid),
            last_payout_amount=last_payout.amount if last_payout else Decimal("0"),
            last_payout_date=last_payout.created_at if last_payout else None,
            total_vehicles=vehicle_count,
            active_leases=active_leases,
        ),
    )


async def _create_manual_entry(
    *,
    transaction_type: InvestorLedgerType,
    investor_id: int,
    payload: InvestorLedgerTransactionCreate,
    db: AsyncSession,
    current_user: User,
) -> InvestorLedgerEntry:
    if current_user.role != UserRole.tenant_admin:
        raise AuthorizationError(title="Permission Denied", message="Only tenant admins can record transactions.")
    investor = await _resolve_investor(db, current_user, investor_id)

    vehicle = None
    if payload.vehicle_id is not None:
        vehicle = (
            await db.execute(
                select(Vehicle).where(
                    Vehicle.id == payload.vehicle_id,
                    Vehicle.owner_id == investor.id,
                    Vehicle.tenant_id == current_user.tenant_id,
                )
            )
        ).scalars().first()
        if not vehicle:
            raise BadRequestError(title="Invalid Vehicle", message="Vehicle is not owned by this investor.")

    if transaction_type == InvestorLedgerType.payout:
        await db.execute(select(User.id).where(User.id == investor.id).with_for_update())
        available = (
            await db.execute(
                select(
                    func.coalesce(
                        func.sum(
                            case(
                                (InvestorLedgerEntry.transaction_type == InvestorLedgerType.revenue_share,
                                 InvestorLedgerEntry.amount),
                                (InvestorLedgerEntry.transaction_type == InvestorLedgerType.maintenance_deduction,
                                 -InvestorLedgerEntry.amount),
                                (InvestorLedgerEntry.transaction_type == InvestorLedgerType.payout,
                                 -InvestorLedgerEntry.amount),
                                else_=0,
                            )
                        ),
                        0,
                    )
                ).where(
                    InvestorLedgerEntry.tenant_id == investor.tenant_id,
                    InvestorLedgerEntry.investor_id == investor.id,
                )
            )
        ).scalar_one()
        if payload.amount > Decimal(available):
            raise BadRequestError(
                title="Payout Exceeds Balance",
                message="The payout cannot exceed the investor's available balance.",
            )

    entry = InvestorLedgerEntry(
        tenant_id=investor.tenant_id,
        investor_id=investor.id,
        vehicle_id=vehicle.id if vehicle else None,
        transaction_type=transaction_type,
        amount=payload.amount,
        currency_code="KES",
        status=(
            InvestorLedgerStatus.paid
            if transaction_type == InvestorLedgerType.payout
            else InvestorLedgerStatus.cleared
        ),
        description=payload.description.strip(),
        period_start=datetime.now(PLATFORM_TZ).date(),
        created_by=current_user.id,
    )
    db.add(entry)
    await db.commit()
    await db.refresh(entry)
    entry.vehicle = vehicle
    return entry


@router.post("/{investor_id}/deductions", response_model=InvestorLedgerEntryOut, status_code=201)
@limiter.limit("30/minute")
async def record_investor_deduction(
    request: Request,
    investor_id: int,
    payload: InvestorLedgerTransactionCreate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    return await _create_manual_entry(
        transaction_type=InvestorLedgerType.maintenance_deduction,
        investor_id=investor_id,
        payload=payload,
        db=db,
        current_user=current_user,
    )


@router.post("/{investor_id}/payouts", response_model=InvestorLedgerEntryOut, status_code=201)
@limiter.limit("30/minute")
async def record_investor_payout(
    request: Request,
    investor_id: int,
    payload: InvestorLedgerTransactionCreate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    return await _create_manual_entry(
        transaction_type=InvestorLedgerType.payout,
        investor_id=investor_id,
        payload=payload,
        db=db,
        current_user=current_user,
    )
