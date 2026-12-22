"""Shared reads for agency partner endpoints.

Every query names the agency's tenant explicitly as well as relying on RLS,
so a mistake in one layer can never expose another agency's partners.
"""
from datetime import date, datetime
from typing import Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import BadRequestError, NotFoundError
from app.models.tenants import Tenant
from app.models.vehicles import Vehicle
from app.partners.cycles import PayoutCycle, cycle_containing, cycles_between
from app.partners.earnings import PLATFORM_TZ
from app.partners.models import (
    Partner,
    PartnerAgreement,
    PartnerAgreementStatus,
    PartnerLedgerEntry,
    PartnerTrip,
    PartnerVehicleAssignment,
)
from app.partners.statements import CycleStatement, EntryFacts, TripFacts, cycle_statement
from app.partners.monthly_queries import partner_monthly_days


def local_today(now: datetime) -> date:
    return now.astimezone(PLATFORM_TZ).date()


def account_status(partner: Partner) -> str:
    if not partner.is_active:
        return "inactive"
    if partner.is_suspended:
        return "suspended"
    if not partner.password_hash:
        return "invited"
    return "active"


async def get_partner(db: AsyncSession, tenant_id: int, partner_id: int, *, for_update: bool = False) -> Partner:
    stmt = select(Partner).where(Partner.id == partner_id, Partner.tenant_id == tenant_id)
    if for_update:
        stmt = stmt.with_for_update()
    partner = (await db.execute(stmt)).scalar_one_or_none()
    if partner is None:
        raise NotFoundError(title="Partner Not Found", message="This partner doesn't exist in your agency.")
    return partner


async def agency_name(db: AsyncSession, tenant_id: int) -> str:
    name = (await db.execute(select(Tenant.name).where(Tenant.id == tenant_id))).scalar_one_or_none()
    return name or "Your agency"


async def current_agreement(
    db: AsyncSession, tenant_id: int, partner_id: int, *, for_update: bool = False
) -> Optional[PartnerAgreement]:
    """The active agreement, or failing that the most recent ended one."""
    stmt = (
        select(PartnerAgreement)
        .where(PartnerAgreement.tenant_id == tenant_id, PartnerAgreement.partner_id == partner_id)
        .order_by(
            (PartnerAgreement.status == PartnerAgreementStatus.active).desc(),
            PartnerAgreement.starts_on.desc(),
            PartnerAgreement.id.desc(),
        )
        .limit(1)
    )
    if for_update:
        stmt = stmt.with_for_update()
    return (await db.execute(stmt)).scalar_one_or_none()


async def live_agreement(db: AsyncSession, tenant_id: int, partner_id: int) -> Optional[PartnerAgreement]:
    """The running partnership, or None before the contract is signed (or after it ended)."""
    agreement = await current_agreement(db, tenant_id, partner_id)
    return agreement if agreement is not None and agreement.status == PartnerAgreementStatus.active else None


async def require_active_agreement(
    db: AsyncSession, tenant_id: int, partner_id: int, *, for_update: bool = False
) -> PartnerAgreement:
    agreement = await current_agreement(db, tenant_id, partner_id, for_update=for_update)
    if agreement is None or agreement.status != PartnerAgreementStatus.active:
        raise BadRequestError(
            title="No Live Partnership",
            message="This partner's contract needs to be signed by both sides first.",
        )
    return agreement


async def open_assignments(db: AsyncSession, tenant_id: int, partner_id: int) -> list[tuple]:
    """(assignment, vehicle) pairs for the partner's cars right now."""
    rows = await db.execute(
        select(PartnerVehicleAssignment, Vehicle)
        .join(Vehicle, Vehicle.id == PartnerVehicleAssignment.vehicle_id)
        .where(
            PartnerVehicleAssignment.tenant_id == tenant_id,
            PartnerVehicleAssignment.partner_id == partner_id,
            PartnerVehicleAssignment.unassigned_at.is_(None),
        )
        .order_by(PartnerVehicleAssignment.assigned_at)
    )
    return list(rows.all())


def cycle_for(agreement: PartnerAgreement, on: date, requested_start: Optional[date] = None) -> PayoutCycle:
    """The cycle money should be attributed to: the requested one (validated)
    or the one containing ``on``."""
    last_day = agreement.ended_on or on
    if requested_start is None:
        day = min(on, last_day)
        if day < agreement.starts_on:
            raise BadRequestError(
                title="Agreement Not Started",
                message=f"This partnership starts on {agreement.starts_on:%d %b %Y}. Nothing can be paid before then.",
            )
        return cycle_containing(day, agreement.starts_on, agreement.payout_day, agreement.ended_on)

    if not agreement.starts_on <= requested_start <= last_day:
        raise BadRequestError(title="Invalid Cycle", message="That date isn't within this partnership.")
    cycle = cycle_containing(requested_start, agreement.starts_on, agreement.payout_day, agreement.ended_on)
    if cycle.start != requested_start:
        raise BadRequestError(
            title="Invalid Cycle",
            message=f"Payout cycles start on {cycle.start:%d %b %Y}. Choose a cycle's first day.",
        )
    return cycle


def agreement_cycles(agreement: PartnerAgreement, today: date) -> list[PayoutCycle]:
    """Every payout cycle of the agreement up to the one containing today, newest first."""
    return list(cycles_between(agreement.starts_on, today, agreement.payout_day, agreement.ended_on))[::-1]


async def statement_for(
    db: AsyncSession,
    tenant_id: int,
    partner_id: int,
    agreement: Optional[PartnerAgreement],
    now: datetime,
    cycle: Optional[PayoutCycle] = None,
) -> Optional[CycleStatement]:
    """The partner's statement for ``cycle`` (validate it with ``cycle_for``),
    or by default the cycle containing today (or the final cycle of an ended
    agreement). None before the partnership starts."""
    if agreement is None:
        return None
    if cycle is None:
        today = local_today(now)
        day = min(today, agreement.ended_on) if agreement.ended_on else today
        if day < agreement.starts_on:
            return None
        cycle = cycle_containing(day, agreement.starts_on, agreement.payout_day, agreement.ended_on)

    trips = (
        await db.execute(
            select(PartnerTrip).where(PartnerTrip.tenant_id == tenant_id, PartnerTrip.partner_id == partner_id)
        )
    ).scalars().all()
    entries = (
        await db.execute(
            select(PartnerLedgerEntry).where(
                PartnerLedgerEntry.tenant_id == tenant_id, PartnerLedgerEntry.partner_id == partner_id
            )
        )
    ).scalars().all()

    return cycle_statement(
        cycle,
        trips=[TripFacts(t.id, t.started_at, t.ended_at, t.rate, t.rate_type, t.end_reason) for t in trips],
        entries=[
            EntryFacts(
                id=e.id,
                entry_type=e.entry_type.value,
                amount=e.amount,
                period_date=e.period_date,
                trip_id=e.trip_id,
                day_index=e.day_index,
                reverses_entry_id=e.reverses_entry_id,
                assignment_id=e.assignment_id,
            )
            for e in entries
        ],
        now=now,
        monthly=await partner_monthly_days(db, agreement, local_today(now)),
    )
