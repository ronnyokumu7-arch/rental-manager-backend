"""The partner portal's data: read-only, about the signed-in partner only.

Every route runs in the partner's RLS session (``get_current_partner`` sets
app.partner_id / app.partner_tenant_id and nothing else), so the database
refuses other partners' rows and all core data such as bookings and clients.
Queries also name the partner and agency explicitly, and responses are
allow-listed in ``schemas.py``. Car queries select named columns only, so the
agency's client price is never even loaded.
"""
from collections import defaultdict
from datetime import date
from decimal import Decimal
from typing import Literal, Optional

from fastapi import APIRouter, Depends, Query
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.database import get_db
from app.models.tenant_profile import TenantProfile
from app.models.tenants import Tenant
from app.models.vehicles import Vehicle
from app.partners.agency.lookups import (
    agreement_cycles,
    current_agreement,
    cycle_for,
    local_today,
    statement_for,
)
from app.partners.agency.presenters import statement_out
from app.partners.agency.schemas import CycleStatementOut, LedgerCycleOut, LedgerFiltersOut, LedgerVehicleOut
from app.partners.dependencies import get_current_partner
from app.partners.ledger_queries import LedgerFilter, kept_earnings, ledger_rows, ledger_vehicles
from app.partners.models import Partner, PartnerAgreement, PartnerTrip, PartnerTripStatus, PartnerVehicleAssignment
from app.partners.portal.schemas import (
    PortalAgencyOut,
    PortalAgreementOut,
    PortalCarOut,
    PortalEntryOut,
    PortalPayoutDetailsOut,
    PortalRunningTripOut,
    PortalSummaryOut,
    PortalTripOut,
)
from app.partners.portal.wording import car_name, car_state, end_note, last4
from app.partners.security import utcnow
from app.partners.monthly import personal_day_price

router = APIRouter(prefix="/partner", tags=["partner-portal"])

ZERO = Decimal("0.00")


def _sum(amounts) -> Decimal:
    return sum(amounts, ZERO).quantize(ZERO)


def _agreement_out(agreement: Optional[PartnerAgreement]) -> Optional[PortalAgreementOut]:
    if agreement is None:
        return None
    return PortalAgreementOut(
        status=agreement.status.value,
        starts_on=agreement.starts_on,
        ended_on=agreement.ended_on,
        payout_day=agreement.payout_day,
        lease_ends_on=agreement.lease_ends_on,
    )


async def _agency(db: AsyncSession, tenant_id: int) -> PortalAgencyOut:
    tenant = (
        await db.execute(select(Tenant.name, Tenant.email, Tenant.phone_number).where(Tenant.id == tenant_id))
    ).first()
    profile = (
        await db.execute(
            select(TenantProfile.company_name, TenantProfile.phone, TenantProfile.email).where(
                TenantProfile.tenant_id == tenant_id
            )
        )
    ).first()
    return PortalAgencyOut(
        name=(profile.company_name if profile and profile.company_name else None) or (tenant.name if tenant else "Your agency"),
        phone=(profile.phone if profile else None) or (tenant.phone_number if tenant else None),
        email=(profile.email if profile else None) or (tenant.email if tenant else None),
    )


@router.get("/summary", response_model=PortalSummaryOut)
async def summary(partner: Partner = Depends(get_current_partner), db: AsyncSession = Depends(get_db)):
    tid, pid = partner.tenant_id, partner.id
    agreement = await current_agreement(db, tid, pid)
    statement = await statement_for(db, tid, pid, agreement, utcnow())

    pay = (
        await db.execute(
            select(PartnerVehicleAssignment.rate_type, PartnerVehicleAssignment.daily_rate).where(
                PartnerVehicleAssignment.tenant_id == tid,
                PartnerVehicleAssignment.partner_id == pid,
                PartnerVehicleAssignment.unassigned_at.is_(None),
            )
        )
    ).all()
    cars_total = len(pay)
    monthly = [rate for kind, rate in pay if kind == "monthly"]
    cars_on_trip = (
        await db.execute(
            select(func.count(func.distinct(PartnerTrip.vehicle_id))).where(
                PartnerTrip.tenant_id == tid,
                PartnerTrip.partner_id == pid,
                PartnerTrip.status == PartnerTripStatus.active,
            )
        )
    ).scalar_one()

    return PortalSummaryOut(
        agency=await _agency(db, tid),
        agreement=_agreement_out(agreement),
        statement=statement_out(statement),
        cars_total=cars_total,
        cars_on_trip=cars_on_trip,
        earned_total=_sum(a for _, _, a in await kept_earnings(db, tid, pid)),
        daily_cars=cars_total - len(monthly),
        monthly_cars=len(monthly),
        monthly_pay=_sum(monthly),
    )


@router.get("/payout-details", response_model=PortalPayoutDetailsOut)
async def payout_details(partner: Partner = Depends(get_current_partner)):
    return PortalPayoutDetailsOut(
        mpesa_phone=partner.mpesa_phone,
        bank_name=partner.bank_name,
        bank_account_name=partner.bank_account_name,
        bank_account_last4=last4(partner.bank_account_number),
    )


@router.get("/cars", response_model=list[PortalCarOut])
async def cars(partner: Partner = Depends(get_current_partner), db: AsyncSession = Depends(get_db)):
    tid, pid = partner.tenant_id, partner.id
    rows = (
        await db.execute(
            select(
                PartnerVehicleAssignment.vehicle_id,
                PartnerVehicleAssignment.daily_rate,
                PartnerVehicleAssignment.assigned_at,
                PartnerVehicleAssignment.agreement_id,
                PartnerVehicleAssignment.proposed_daily_rate,
                PartnerVehicleAssignment.proposed_rate_type,
                PartnerVehicleAssignment.rate_type,
                PartnerVehicleAssignment.personal_rate,
                Vehicle.make,
                Vehicle.model,
                Vehicle.year,
                Vehicle.plate_number,
                Vehicle.status,
            )
            .join(Vehicle, Vehicle.id == PartnerVehicleAssignment.vehicle_id)
            .where(
                PartnerVehicleAssignment.tenant_id == tid,
                PartnerVehicleAssignment.partner_id == pid,
                PartnerVehicleAssignment.unassigned_at.is_(None),
            )
            .order_by(PartnerVehicleAssignment.assigned_at)
        )
    ).all()
    if not rows:
        return []
    ids = [r.vehicle_id for r in rows]

    running = {
        t.vehicle_id: t
        for t in (
            await db.execute(
                select(PartnerTrip.vehicle_id, PartnerTrip.destination, PartnerTrip.started_at, PartnerTrip.scheduled_return_at)
                .where(
                    PartnerTrip.tenant_id == tid,
                    PartnerTrip.partner_id == pid,
                    PartnerTrip.status == PartnerTripStatus.active,
                    PartnerTrip.vehicle_id.in_(ids),
                )
            )
        ).all()
    }
    trip_counts = dict(
        (
            await db.execute(
                select(PartnerTrip.vehicle_id, func.count())
                .where(
                    PartnerTrip.tenant_id == tid,
                    PartnerTrip.partner_id == pid,
                    PartnerTrip.vehicle_id.in_(ids),
                    PartnerTrip.status != PartnerTripStatus.cancelled,
                )
                .group_by(PartnerTrip.vehicle_id)
            )
        ).all()
    )

    totals: dict[int, list[Decimal]] = defaultdict(list)
    for _, vid, amount in await kept_earnings(db, tid, pid, vehicle_ids=ids):
        totals[vid].append(amount)
    this_cycle: dict[int, list[Decimal]] = defaultdict(list)
    statement = await statement_for(db, tid, pid, await current_agreement(db, tid, pid), utcnow())
    if statement is not None:
        for _, vid, amount in await kept_earnings(
            db, tid, pid, vehicle_ids=ids, period_from=statement.cycle.start, period_to=statement.cycle.end
        ):
            this_cycle[vid].append(amount)

    result = []
    for r in rows:
        trip = running.get(r.vehicle_id)
        status = r.status.value if hasattr(r.status, "value") else str(r.status)
        result.append(
            PortalCarOut(
                vehicle_id=r.vehicle_id,
                make=r.make,
                model=r.model,
                year=r.year,
                plate_number=r.plate_number,
                state=car_state(status, trip is not None),
                daily_rate=r.daily_rate,
                with_partner_since=r.assigned_at,
                waiting_for_contract=r.agreement_id is None,
                proposed_daily_rate=r.proposed_daily_rate,
                proposed_rate_type=r.proposed_rate_type,
                rate_type=r.rate_type,
                personal_rate=personal_day_price(r.daily_rate, r.personal_rate) if r.rate_type == "monthly" else None,
                current_trip=(
                    PortalRunningTripOut(
                        destination=trip.destination, started_at=trip.started_at, due_back_at=trip.scheduled_return_at
                    )
                    if trip
                    else None
                ),
                earned_this_cycle=_sum(this_cycle[r.vehicle_id]),
                earned_total=_sum(totals[r.vehicle_id]),
                trips_total=trip_counts.get(r.vehicle_id, 0),
            )
        )
    return result


@router.get("/trips", response_model=list[PortalTripOut])
async def trips(
    limit: int = Query(30, ge=1, le=100),
    before_id: Optional[int] = Query(None, ge=1),
    status: Optional[Literal["active", "completed", "cancelled"]] = Query(None),
    vehicle_id: Optional[int] = Query(None, ge=1),
    partner: Partner = Depends(get_current_partner),
    db: AsyncSession = Depends(get_db),
):
    """Newest first. A car that has left the partner shows without its plate."""
    tid, pid = partner.tenant_id, partner.id
    stmt = (
        select(PartnerTrip, Vehicle.plate_number, Vehicle.make, Vehicle.model, Vehicle.year)
        .outerjoin(Vehicle, Vehicle.id == PartnerTrip.vehicle_id)
        .where(PartnerTrip.tenant_id == tid, PartnerTrip.partner_id == pid)
    )
    if before_id is not None:
        stmt = stmt.where(PartnerTrip.id < before_id)
    if status is not None:
        stmt = stmt.where(PartnerTrip.status == PartnerTripStatus(status))
    if vehicle_id is not None:
        stmt = stmt.where(PartnerTrip.vehicle_id == vehicle_id)
    rows = (await db.execute(stmt.order_by(PartnerTrip.id.desc()).limit(limit))).all()
    if not rows:
        return []

    earned: dict[int, list[Decimal]] = defaultdict(list)
    for trip_id, _, amount in await kept_earnings(db, tid, pid, trip_ids=[r.PartnerTrip.id for r in rows]):
        earned[trip_id].append(amount)

    result = []
    for r in rows:
        t = r.PartnerTrip
        ended_early = t.end_reason is not None
        result.append(
            PortalTripOut(
                id=t.id,
                vehicle_id=t.vehicle_id,
                plate_number=r.plate_number,
                car_name=car_name(r.make, r.model, r.year),
                destination=t.destination,
                status=t.status.value,
                started_at=t.started_at,
                due_back_at=t.scheduled_return_at,
                ended_at=t.ended_at,
                ended_early=ended_early,
                end_note=end_note(t.end_reason),
                rate=t.rate,
                rate_type="monthly" if t.rate_type == "monthly" else "daily",
                days_earned=len(earned[t.id]),
                earned=_sum(earned[t.id]),
            )
        )
    return result


@router.get("/ledger", response_model=list[PortalEntryOut])
async def ledger(
    limit: int = Query(50, ge=1, le=200),
    before_id: Optional[int] = Query(None, ge=1),
    entry_type: Optional[Literal["earning", "deduction", "payout"]] = Query(None),
    vehicle_id: Optional[int] = Query(None, ge=1),
    period_from: Optional[date] = Query(None),
    period_to: Optional[date] = Query(None),
    partner: Partner = Depends(get_current_partner),
    db: AsyncSession = Depends(get_db),
):
    f = LedgerFilter(limit, before_id, entry_type, vehicle_id, period_from, period_to).validate()
    return [
        PortalEntryOut(
            id=row.entry.id,
            entry_type=row.entry.entry_type.value,
            amount=row.entry.amount,
            currency_code=row.entry.currency_code,
            period_date=row.entry.period_date,
            vehicle_id=row.entry.vehicle_id,
            trip_id=row.entry.trip_id,
            day_index=row.entry.day_index,
            description=row.entry.description,
            payout_method=row.entry.payout_method,
            payout_reference=row.entry.payout_reference,
            reverses_entry_id=row.entry.reverses_entry_id,
            reversed=row.reversed,
            trip_destination=row.trip_destination,
            created_at=row.entry.created_at,
        )
        for row in await ledger_rows(db, partner.tenant_id, partner.id, f)
    ]


@router.get("/ledger/filters", response_model=LedgerFiltersOut)
async def ledger_filters(partner: Partner = Depends(get_current_partner), db: AsyncSession = Depends(get_db)):
    agreement = await current_agreement(db, partner.tenant_id, partner.id)
    today = local_today(utcnow())
    cycles = agreement_cycles(agreement, today) if agreement is not None else []
    return LedgerFiltersOut(
        cycles=[LedgerCycleOut(start=c.start, end=c.end, current=c.contains(today)) for c in cycles],
        vehicles=[
            LedgerVehicleOut(id=vid, plate_number=plate)
            for vid, plate in await ledger_vehicles(db, partner.tenant_id, partner.id)
        ],
    )


@router.get("/statement", response_model=Optional[CycleStatementOut])
async def statement(
    cycle_start: Optional[date] = Query(None, description="A cycle's first day; omit for the current cycle."),
    partner: Partner = Depends(get_current_partner),
    db: AsyncSession = Depends(get_db),
):
    agreement = await current_agreement(db, partner.tenant_id, partner.id)
    if agreement is None:
        return None
    now = utcnow()
    cycle = cycle_for(agreement, local_today(now), cycle_start) if cycle_start is not None else None
    return statement_out(await statement_for(db, partner.tenant_id, partner.id, agreement, now, cycle))
