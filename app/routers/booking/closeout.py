"""Close-out: check the car in, extra charges, and the deposit (phase 7).

  POST /{id}/check-in/quote          what checking in would do (nothing saved)
  POST /{id}/check-in                return the car (if still out) and check it in
  PUT  /{id}/deposit                 change the deposit asked (before check-in)
  POST /{id}/charges                 add a charge after check-in
  POST /{id}/charges/{cid}/void      remove a charge (owner/admin, reason required)

The numbers come from app/services/checkin.py (the same code the save uses), so
the preview and the result always agree. Client money only: partners never see it.
"""
from datetime import datetime, timezone
from decimal import Decimal
from typing import Optional

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import inspect as sa_inspect, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import AuthorizationError, BadRequestError, NotFoundError, ValidationFailedError
from app.core.limiter import limiter
from app.core.money import WholeMoney
from app.db.database import get_db
from app.dependencies.subscription import require_active_subscription
from app.models.booking_charges import CHARGE_LABELS, BookingCharge, ChargeKind, ChargeStatus
from app.models.bookings import BookingStatus, EarlyEndReason
from app.models.users import User, UserRole
from app.services import checkin, deposits
from app.services.activity_log import ActivityLogService
from app.services.booking_lifecycle import BookingLifecycleService
from app.services.deposits import money_text

router = APIRouter()


class ChargeBody(BaseModel):
    kind: ChargeKind
    amount: WholeMoney = Field(..., gt=0, le=100_000_000)
    note: Optional[str] = Field(default=None, max_length=300)


class CheckInQuoteBody(BaseModel):
    return_mileage: Optional[int] = Field(default=None, ge=0, le=5_000_000)
    charges: list[ChargeBody] = Field(default_factory=list)


class CheckInBody(CheckInQuoteBody):
    note: Optional[str] = Field(default=None, max_length=500)
    # Needed when a running trip is ended well before its return time.
    early_end_reason: Optional[EarlyEndReason] = None
    # A late trip: when the car really came back. Left out: now.
    returned_at: Optional[datetime] = None


class CheckInQuoteOut(BaseModel):
    currency_code: str
    pickup_mileage: Optional[int]
    return_mileage: Optional[int]
    km_driven: Optional[int]
    charges_total: float
    deposit_asked: float
    deposit_paid: float
    deposit_used: float
    deposit_back: float
    extras_billed: float
    client_owes: float
    refund_owed: float
    # True: the trip is still running; checking in also returns the car.
    returning: bool
    # The trip is ending early enough that a reason is needed.
    needs_early_reason: bool = False


class DepositBody(BaseModel):
    amount: WholeMoney = Field(..., ge=0, le=100_000_000)


class VoidChargeBody(BaseModel):
    reason: str = Field(..., min_length=1, max_length=300)

    @field_validator("reason")
    @classmethod
    def _strip(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("Say why the charge is removed.")
        return v


def _out(q: dict, booking) -> CheckInQuoteOut:
    from app.services.booking_lifecycle import EARLY_END_REASON_WINDOW

    expected = booking.scheduled_return_at or booking.end_date
    early = bool(
        booking.status == BookingStatus.active
        and expected is not None
        and datetime.now(timezone.utc) < expected - EARLY_END_REASON_WINDOW
    )
    return CheckInQuoteOut(
        currency_code=q["currency_code"],
        pickup_mileage=q["pickup_mileage"],
        return_mileage=q["return_mileage"],
        km_driven=q["km_driven"],
        charges_total=float(q["charges_total"]),
        deposit_asked=float(q["deposit_asked"]),
        deposit_paid=float(q["deposit_paid"]),
        deposit_used=float(q["deposit_used"]),
        deposit_back=float(q["deposit_back"]),
        extras_billed=float(q["extras_billed"]),
        client_owes=float(q["client_owes"]),
        refund_owed=float(q["refund_owed"]),
        returning=q["returning"],
        needs_early_reason=early,
    )


def _tenant(user: User) -> int:
    if user.tenant_id is None:
        raise AuthorizationError(
            title="No Agency Linked",
            message="Your account isn't linked to an agency. Contact your administrator for access.",
        )
    return user.tenant_id


async def _rollback(db: AsyncSession, user: User) -> None:
    """Undo a dry run. A rollback expires everything loaded in this session, the
    signed-in user included, so reload the user: reading its tenant later would
    otherwise crash."""
    await db.rollback()
    state = sa_inspect(user, raiseerr=False)
    if state is not None and state.session is db.sync_session:
        await db.refresh(user)


async def _booking(db: AsyncSession, booking_id: int, user: User):
    return await BookingLifecycleService._load_booking_locked(db, booking_id, _tenant(user))


@router.post("/{booking_id}/check-in/quote", response_model=CheckInQuoteOut)
@limiter.limit("120/minute")
async def check_in_quote(
    request: Request,
    booking_id: int,
    payload: CheckInQuoteBody,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_active_subscription),
):
    booking = await _booking(db, booking_id, current_user)
    q = await checkin.quote(
        db, booking, return_mileage=payload.return_mileage, charges=checkin.clean_charges(payload.charges)
    )
    out = _out(q, booking)
    await _rollback(db, current_user)          # nothing is saved
    return out


@router.post("/{booking_id}/check-in", response_model=CheckInQuoteOut)
@limiter.limit("20/minute")
async def check_in_booking(
    request: Request,
    booking_id: int,
    payload: CheckInBody,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_active_subscription),
):
    booking = await _booking(db, booking_id, current_user)
    charges = checkin.clean_charges(payload.charges)
    if payload.early_end_reason == EarlyEndReason.other and not (payload.note or "").strip():
        raise ValidationFailedError(
            title="Say Why",
            message="Add a note explaining why the trip is ending early.",
            field_errors={"note": "Why is it ending early?"},
        )
    # Check everything first, so a bad reading never leaves the car half returned.
    q = await checkin.quote(db, booking, return_mileage=payload.return_mileage, charges=charges)
    checkin.check_reading(booking, payload.return_mileage)
    running = booking.status == BookingStatus.active
    if running:
        BookingLifecycleService.return_time(booking, payload.returned_at)
    await _rollback(db, current_user)

    if running:
        await BookingLifecycleService.complete(
            db, booking_id, current_user, early_end_reason=payload.early_end_reason, note=payload.note,
            returned_at=payload.returned_at,
        )
    booking = await _booking(db, booking_id, current_user)
    await checkin.check_in(
        db, booking, user_id=current_user.id, return_mileage=payload.return_mileage, charges=charges, note=payload.note,
    )
    tenant_id = booking.tenant_id
    await db.commit()
    await BookingLifecycleService._invalidate(db, tenant_id)
    await db.refresh(booking)
    q["returning"] = False
    return _out(q, booking)


@router.put("/{booking_id}/deposit", response_model=dict)
@limiter.limit("20/minute")
async def change_deposit(
    request: Request,
    booking_id: int,
    payload: DepositBody,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_active_subscription),
):
    booking = await _booking(db, booking_id, current_user)
    before = Decimal(booking.deposit_amount or 0)
    await deposits.set_deposit(db, booking, payload.amount)
    cur = booking.currency_code or "KES"
    if before != payload.amount:
        await ActivityLogService.log(
            db=db,
            tenant_id=booking.tenant_id,
            user_id=current_user.id,
            action="booking_deposit_changed",
            label="Deposit Changed",
            target_type="booking",
            target_id=booking.id,
            summary={
                "headline": f"Deposit changed from {money_text(cur, before)} to {money_text(cur, payload.amount)}.",
                "booking_number": booking.booking_number,
            },
            details={"from": str(before), "to": str(payload.amount)},
        )
    await db.commit()
    await BookingLifecycleService._invalidate(db, booking.tenant_id)
    return {"deposit_amount": float(payload.amount)}


@router.post("/{booking_id}/charges", response_model=dict, status_code=201)
@limiter.limit("30/minute")
async def add_charge(
    request: Request,
    booking_id: int,
    payload: ChargeBody,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_active_subscription),
):
    """A charge found after check-in (a fine that arrived later...)."""
    booking = await _booking(db, booking_id, current_user)
    if booking.checked_in_at is None:
        raise BadRequestError(
            title="Check the Car In First",
            message="Add charges in the check-in window when the car comes back.",
        )
    [c] = checkin.clean_charges([payload])
    row = BookingCharge(
        tenant_id=booking.tenant_id, booking_id=booking.id, kind=ChargeKind(c.kind), amount=c.amount,
        note=c.note, added_by=current_user.id, created_by=current_user.id,
    )
    db.add(row)
    await db.flush()
    done = await checkin.settle_charges(db, booking)
    cur = booking.currency_code or "KES"
    await ActivityLogService.log(
        db=db,
        tenant_id=booking.tenant_id,
        user_id=current_user.id,
        action="booking_charge_added",
        label="Charge Added",
        target_type="booking",
        target_id=booking.id,
        summary={
            "headline": f"{c.label} charge of {money_text(cur, c.amount)} added"
            + (f": {c.note}." if c.note else "."),
            "booking_number": booking.booking_number,
        },
        details={"charge_id": row.id, **{k: str(v) for k, v in done.items()}},
    )
    await db.commit()
    await BookingLifecycleService._invalidate(db, booking.tenant_id)
    return {"id": row.id}


@router.post("/{booking_id}/charges/{charge_id}/void", response_model=dict)
@limiter.limit("20/minute")
async def void_charge(
    request: Request,
    booking_id: int,
    charge_id: int,
    payload: VoidChargeBody,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_active_subscription),
):
    if not (current_user.role == UserRole.tenant_admin or getattr(current_user, "is_tenant_owner", False)):
        raise AuthorizationError(
            title="Owners and Admins Only",
            message="Only the agency owner or an admin can remove a charge.",
        )
    booking = await _booking(db, booking_id, current_user)
    row = (
        await db.execute(
            select(BookingCharge)
            .where(
                BookingCharge.id == charge_id,
                BookingCharge.booking_id == booking.id,
                BookingCharge.tenant_id == booking.tenant_id,
            )
            .with_for_update()
        )
    ).scalars().first()
    if row is None:
        raise NotFoundError(title="Charge Not Found", message="This charge couldn't be found on this booking.")
    if row.status == ChargeStatus.void:
        raise BadRequestError(title="Already Removed", message="This charge was already removed.")
    row.status = ChargeStatus.void
    row.voided_at = datetime.now(timezone.utc)
    row.voided_by = current_user.id
    row.void_reason = payload.reason
    await db.flush()
    done = await checkin.settle_charges(db, booking)
    cur = booking.currency_code or "KES"
    label = CHARGE_LABELS.get(getattr(row.kind, "value", row.kind), "Charge")
    await ActivityLogService.log(
        db=db,
        tenant_id=booking.tenant_id,
        user_id=current_user.id,
        action="booking_charge_voided",
        label="Charge Removed",
        target_type="booking",
        target_id=booking.id,
        summary={
            "headline": f"{label} charge of {money_text(cur, row.amount)} removed: {payload.reason}.",
            "booking_number": booking.booking_number,
        },
        details={"charge_id": row.id, **{k: str(v) for k, v in done.items()}},
    )
    await db.commit()
    await BookingLifecycleService._invalidate(db, booking.tenant_id)
    return {"id": row.id, "status": "void"}
