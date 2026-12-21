"""Partner money: payouts, deductions, reversals and the ledger history.

The ledger is append-only. A mistake is corrected by reversing the entry:
a new entry of the same type and amount that points at the original, so the
pair nets to zero and the history shows exactly what happened.
"""
from datetime import date
from typing import Literal, Optional

from fastapi import APIRouter, Depends, Query, Request, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import BadRequestError, ConflictError, NotFoundError, ValidationFailedError
from app.core.limiter import limiter
from app.db.database import get_db
from app.models.users import User
from app.partners.agency.deps import require_partner_admin
from app.models.vehicles import Vehicle
from app.partners.agency.lookups import (
    agreement_cycles,
    current_agreement,
    cycle_for,
    get_partner,
    local_today,
    statement_for,
)
from app.partners.agency.presenters import statement_out
from app.partners.agency.schemas import (
    DeductionIn,
    LedgerCycleOut,
    LedgerEntryOut,
    LedgerFiltersOut,
    LedgerVehicleOut,
    PayoutIn,
    ReasonIn,
)
from app.partners.models import (
    Partner,
    PartnerLedgerEntry,
    PartnerLedgerEntryType,
    PartnerTrip,
    PartnerVehicleAssignment,
)
from app.partners.security import utcnow
from app.schemas.standard_response import success_with_data
from app.services.activity_logs.service import ActivityLogService

router = APIRouter(prefix="/partners")

_REFERENCE_REQUIRED = {"mpesa", "bank"}


async def _agreement_for_money(db: AsyncSession, tenant_id: int, partner: Partner):
    agreement = await current_agreement(db, tenant_id, partner.id)
    if agreement is None:
        raise BadRequestError(
            title="No Agreement",
            message=f"{partner.full_name} has no agreement yet, so there's nothing to pay or deduct.",
        )
    return agreement


async def _log(db: AsyncSession, user: User, action: str, label: str, entry: PartnerLedgerEntry, **details) -> None:
    await ActivityLogService.log(
        db=db,
        tenant_id=user.tenant_id,
        user_id=user.id,
        action=action,
        label=label,
        target_type="partner",
        target_id=entry.partner_id,
        details={
            "ledger_entry_id": entry.id,
            "amount": str(entry.amount),
            "cycle_start": str(entry.period_date) if entry.period_date else None,
            **details,
        },
        priority=3,
    )


async def _statement(db: AsyncSession, tenant_id: int, partner_id: int):
    agreement = await current_agreement(db, tenant_id, partner_id)
    return statement_out(await statement_for(db, tenant_id, partner_id, agreement, utcnow()))


@router.get("/{partner_id}/ledger", response_model=list[LedgerEntryOut])
async def list_ledger(
    partner_id: int,
    limit: int = Query(100, ge=1, le=500),
    before_id: Optional[int] = Query(None, ge=1),
    entry_type: Optional[Literal["earning", "deduction", "payout"]] = Query(None),
    vehicle_id: Optional[int] = Query(None, ge=1),
    period_from: Optional[date] = Query(None, description="First day included (a cycle's start)."),
    period_to: Optional[date] = Query(None, description="First day NOT included (a cycle's payday)."),
    user: User = Depends(require_partner_admin),
    db: AsyncSession = Depends(get_db),
):
    """Newest first. Filters match the statement: an entry belongs to the cycle
    its period_date falls in, and a reversal shares its original's type,
    car and period_date, so it is listed alongside it."""
    if period_from is not None and period_to is not None and period_to <= period_from:
        raise BadRequestError(title="Invalid Period", message="The period must end after it starts.")
    await get_partner(db, user.tenant_id, partner_id)
    stmt = select(PartnerLedgerEntry).where(
        PartnerLedgerEntry.tenant_id == user.tenant_id, PartnerLedgerEntry.partner_id == partner_id
    )
    if before_id is not None:
        stmt = stmt.where(PartnerLedgerEntry.id < before_id)
    if entry_type is not None:
        stmt = stmt.where(PartnerLedgerEntry.entry_type == PartnerLedgerEntryType(entry_type))
    if vehicle_id is not None:
        stmt = stmt.where(PartnerLedgerEntry.vehicle_id == vehicle_id)
    if period_from is not None:
        stmt = stmt.where(PartnerLedgerEntry.period_date >= period_from)
    if period_to is not None:
        stmt = stmt.where(PartnerLedgerEntry.period_date < period_to)
    entries = (await db.execute(stmt.order_by(PartnerLedgerEntry.id.desc()).limit(limit))).scalars().all()

    reversed_ids = set(
        (
            await db.execute(
                select(PartnerLedgerEntry.reverses_entry_id).where(
                    PartnerLedgerEntry.tenant_id == user.tenant_id,
                    PartnerLedgerEntry.partner_id == partner_id,
                    PartnerLedgerEntry.reverses_entry_id.in_([e.id for e in entries]),
                )
            )
        ).scalars()
    )
    trip_ids = {e.trip_id for e in entries if e.trip_id is not None}
    destinations = (
        dict(
            (
                await db.execute(
                    select(PartnerTrip.id, PartnerTrip.destination).where(
                        PartnerTrip.tenant_id == user.tenant_id,
                        PartnerTrip.partner_id == partner_id,
                        PartnerTrip.id.in_(trip_ids),
                    )
                )
            ).all()
        )
        if trip_ids
        else {}
    )
    result = []
    for e in entries:
        out = LedgerEntryOut.model_validate(e)
        out.entry_type = e.entry_type.value
        out.reversed = e.id in reversed_ids
        out.trip_destination = destinations.get(e.trip_id) if e.trip_id is not None else None
        result.append(out)
    return result


@router.get("/{partner_id}/ledger/filters", response_model=LedgerFiltersOut)
async def ledger_filters(
    partner_id: int,
    user: User = Depends(require_partner_admin),
    db: AsyncSession = Depends(get_db),
):
    """The payout cycles and cars the partner's transactions can be filtered by."""
    await get_partner(db, user.tenant_id, partner_id)
    agreement = await current_agreement(db, user.tenant_id, partner_id)
    today = local_today(utcnow())
    cycles = agreement_cycles(agreement, today) if agreement is not None else []
    vehicles = (
        await db.execute(
            select(Vehicle.id, Vehicle.plate_number)
            .where(
                Vehicle.tenant_id == user.tenant_id,
                Vehicle.id.in_(
                    select(PartnerLedgerEntry.vehicle_id).where(
                        PartnerLedgerEntry.tenant_id == user.tenant_id,
                        PartnerLedgerEntry.partner_id == partner_id,
                        PartnerLedgerEntry.vehicle_id.is_not(None),
                    )
                ),
            )
            .order_by(Vehicle.plate_number)
        )
    ).all()
    return LedgerFiltersOut(
        cycles=[LedgerCycleOut(start=c.start, end=c.end, current=c.contains(today)) for c in cycles],
        vehicles=[LedgerVehicleOut(id=v.id, plate_number=v.plate_number) for v in vehicles],
    )


@router.post("/{partner_id}/payouts", status_code=status.HTTP_201_CREATED)
@limiter.limit("30/minute")
async def record_payout(
    request: Request,
    partner_id: int,
    payload: PayoutIn,
    user: User = Depends(require_partner_admin),
    db: AsyncSession = Depends(get_db),
):
    if payload.method in _REFERENCE_REQUIRED and not payload.reference:
        raise ValidationFailedError(
            title="Reference Required",
            message="Add the transaction reference so the partner can match this payment.",
            field_errors={"reference": "Required for M-Pesa and bank payouts"},
        )
    partner = await get_partner(db, user.tenant_id, partner_id, for_update=True)
    agreement = await _agreement_for_money(db, user.tenant_id, partner)
    cycle = cycle_for(agreement, local_today(utcnow()), payload.cycle_start)

    entry = PartnerLedgerEntry(
        tenant_id=user.tenant_id,
        partner_id=partner.id,
        entry_type=PartnerLedgerEntryType.payout,
        amount=payload.amount,
        period_date=cycle.start,
        description=payload.note or f"Payout for {cycle.start:%d %b} – {cycle.last_day:%d %b %Y}",
        payout_method=payload.method,
        payout_reference=payload.reference,
        created_by=user.id,
    )
    db.add(entry)
    await db.flush()
    await db.refresh(entry)  # load database-filled columns (created_at...)
    await _log(db, user, "partner_payout_recorded", "Partner Payout Recorded", entry, method=payload.method, reference=payload.reference)
    await db.commit()
    return success_with_data(
        "Payout Recorded",
        f"{payload.amount:,.2f} paid to {partner.full_name} for the cycle ending {cycle.end:%d %b %Y}.",
        {
            "entry": LedgerEntryOut.model_validate(entry).model_copy(update={"entry_type": "payout"}).model_dump(mode="json"),
            "statement": (s.model_dump(mode="json") if (s := await _statement(db, user.tenant_id, partner.id)) else None),
        },
    )


@router.post("/{partner_id}/deductions", status_code=status.HTTP_201_CREATED)
@limiter.limit("30/minute")
async def record_deduction(
    request: Request,
    partner_id: int,
    payload: DeductionIn,
    user: User = Depends(require_partner_admin),
    db: AsyncSession = Depends(get_db),
):
    partner = await get_partner(db, user.tenant_id, partner_id, for_update=True)
    agreement = await _agreement_for_money(db, user.tenant_id, partner)
    cycle = cycle_for(agreement, local_today(utcnow()), payload.cycle_start)

    if payload.vehicle_id is not None:
        # Only a car this partner has (or had) at this agency.
        owned = (
            await db.execute(
                select(PartnerVehicleAssignment.id).where(
                    PartnerVehicleAssignment.tenant_id == user.tenant_id,
                    PartnerVehicleAssignment.partner_id == partner.id,
                    PartnerVehicleAssignment.vehicle_id == payload.vehicle_id,
                ).limit(1)
            )
        ).first()
        if owned is None:
            raise BadRequestError(title="Not This Partner's Car", message="Choose one of this partner's cars.")

    entry = PartnerLedgerEntry(
        tenant_id=user.tenant_id,
        partner_id=partner.id,
        vehicle_id=payload.vehicle_id,
        entry_type=PartnerLedgerEntryType.deduction,
        amount=payload.amount,
        period_date=cycle.start,
        description=payload.reason,
        created_by=user.id,
    )
    db.add(entry)
    await db.flush()
    await db.refresh(entry)  # load database-filled columns (created_at...)
    await _log(db, user, "partner_deduction_recorded", "Partner Deduction Recorded", entry, reason=payload.reason)
    await db.commit()
    return success_with_data(
        "Deduction Recorded",
        f"{payload.amount:,.2f} deducted from {partner.full_name}'s payout for the cycle ending {cycle.end:%d %b %Y}.",
        {
            "entry": LedgerEntryOut.model_validate(entry).model_copy(update={"entry_type": "deduction"}).model_dump(mode="json"),
            "statement": (s.model_dump(mode="json") if (s := await _statement(db, user.tenant_id, partner.id)) else None),
        },
    )


@router.post("/{partner_id}/ledger/{entry_id}/reverse", status_code=status.HTTP_201_CREATED)
@limiter.limit("20/minute")
async def reverse_entry(
    request: Request,
    partner_id: int,
    entry_id: int,
    payload: ReasonIn,
    user: User = Depends(require_partner_admin),
    db: AsyncSession = Depends(get_db),
):
    partner = await get_partner(db, user.tenant_id, partner_id, for_update=True)
    original = (
        await db.execute(
            select(PartnerLedgerEntry).where(
                PartnerLedgerEntry.id == entry_id,
                PartnerLedgerEntry.tenant_id == user.tenant_id,
                PartnerLedgerEntry.partner_id == partner.id,
            )
        )
    ).scalar_one_or_none()
    if original is None:
        raise NotFoundError(title="Entry Not Found", message="This entry isn't on this partner's ledger.")
    if original.reverses_entry_id is not None:
        raise BadRequestError(title="Can't Reverse A Reversal", message="Record a new entry instead.")

    reversal = PartnerLedgerEntry(
        tenant_id=user.tenant_id,
        partner_id=partner.id,
        vehicle_id=original.vehicle_id,
        entry_type=original.entry_type,
        amount=original.amount,
        currency_code=original.currency_code,
        period_date=original.period_date,
        description=f"Reversal: {payload.reason}",
        reverses_entry_id=original.id,
        created_by=user.id,
    )
    db.add(reversal)
    try:
        await db.flush()
    except IntegrityError:
        await db.rollback()
        raise ConflictError(title="Already Reversed", message="This entry has already been reversed.")
    await db.refresh(reversal)
    await _log(db, user, "partner_ledger_reversed", "Partner Ledger Entry Reversed", reversal, reverses_entry_id=original.id, reason=payload.reason)
    await db.commit()
    return success_with_data(
        "Entry Reversed",
        f"The {original.entry_type.value} of {original.amount:,.2f} was reversed.",
        {
            "entry": LedgerEntryOut.model_validate(reversal).model_copy(update={"entry_type": original.entry_type.value}).model_dump(mode="json"),
            "statement": (s.model_dump(mode="json") if (s := await _statement(db, user.tenant_id, partner.id)) else None),
        },
    )
