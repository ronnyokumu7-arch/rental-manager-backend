"""Partner money: payouts, deductions, reversals and the ledger history.

The ledger is append-only. A mistake is corrected by reversing the entry:
a new entry of the same type and amount that points at the original, so the
pair nets to zero and the history shows exactly what happened.
"""
from typing import Optional

from fastapi import APIRouter, Depends, Query, Request, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import BadRequestError, ConflictError, NotFoundError, ValidationFailedError
from app.core.limiter import limiter
from app.db.database import get_db
from app.models.users import User
from app.partners.agency.deps import require_partner_admin
from app.partners.agency.lookups import current_agreement, get_partner, local_today, statement_for, cycle_for
from app.partners.agency.presenters import statement_out
from app.partners.agency.schemas import DeductionIn, LedgerEntryOut, PayoutIn, ReasonIn
from app.partners.models import (
    Partner,
    PartnerLedgerEntry,
    PartnerLedgerEntryType,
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
    user: User = Depends(require_partner_admin),
    db: AsyncSession = Depends(get_db),
):
    await get_partner(db, user.tenant_id, partner_id)
    stmt = select(PartnerLedgerEntry).where(
        PartnerLedgerEntry.tenant_id == user.tenant_id, PartnerLedgerEntry.partner_id == partner_id
    )
    if before_id is not None:
        stmt = stmt.where(PartnerLedgerEntry.id < before_id)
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
    result = []
    for e in entries:
        out = LedgerEntryOut.model_validate(e)
        out.entry_type = e.entry_type.value
        out.reversed = e.id in reversed_ids
        result.append(out)
    return result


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
