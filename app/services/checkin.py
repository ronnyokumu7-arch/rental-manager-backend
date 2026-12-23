"""Check the car in: the return reading, extra charges, and the deposit.

One step at the end of a trip (phase 7, user decisions 2026-12-23):
  - the return mileage (must not be below the pickup reading); the car's own
    mileage updates by itself, so there's no separate "log mileage" step;
  - extra charges the agency adds (late return, fuel, damage...). No charge is
    ever worked out automatically: staff type each one;
  - the deposit covers the charges first. The deposit invoice drops to what it
    covered; whatever is left of the deposit shows as owed back to the client
    (paid back with Record refund, like any refund). Charges above the deposit
    go on an "extras" invoice the client pays through the payment link.
A trip that was ended automatically (or the old way) is checked in afterwards
with the same step. Charges can still be added or removed after check-in; the
deposit and the extras invoice are worked out again each time.

Flush only: callers commit.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
from typing import Any, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import BadRequestError, ValidationFailedError
from app.models.booking_charges import CHARGE_LABELS, BookingCharge, ChargeKind, ChargeStatus
from app.models.bookings import Booking, BookingStatus
from app.models.vehicles import Vehicle, VehicleStatus
from app.services.booking_money import DEPOSIT, EXTRAS, booking_money
from app.services.deposits import extras_due_date, live_invoice, money_text, new_invoice, set_amount

ZERO = Decimal("0")
CENT = Decimal("0.01")
MAX_CHARGES = 20


@dataclass
class ChargeIn:
    kind: str
    amount: Decimal
    note: Optional[str] = None

    @property
    def label(self) -> str:
        return CHARGE_LABELS.get(self.kind, "Charge")


def clean_charges(raw: list[Any]) -> list[ChargeIn]:
    """Check what staff typed. Raises with the row that's wrong."""
    if len(raw) > MAX_CHARGES:
        raise ValidationFailedError(
            title="Too Many Charges",
            message=f"Add up to {MAX_CHARGES} charges at a time.",
            field_errors={"charges": f"Up to {MAX_CHARGES}"},
        )
    out: list[ChargeIn] = []
    for i, c in enumerate(raw):
        kind = getattr(c, "kind", None) if not isinstance(c, dict) else c.get("kind")
        amount = getattr(c, "amount", None) if not isinstance(c, dict) else c.get("amount")
        note = getattr(c, "note", None) if not isinstance(c, dict) else c.get("note")
        kind = getattr(kind, "value", kind)
        if kind not in CHARGE_LABELS:
            raise ValidationFailedError(
                title="Choose a Charge Type",
                message="Pick what each charge is for.",
                field_errors={f"charges.{i}.kind": "Choose a type"},
            )
        try:
            value = Decimal(str(amount)).quantize(CENT, rounding=ROUND_HALF_UP)
        except Exception:
            value = ZERO
        if value <= 0:
            raise ValidationFailedError(
                title="Enter an Amount",
                message=f"Enter an amount above 0 for the {CHARGE_LABELS[kind].lower()} charge.",
                field_errors={f"charges.{i}.amount": "Above 0"},
            )
        note = (note or "").strip()[:300] or None
        if kind == ChargeKind.other.value and not note:
            raise ValidationFailedError(
                title="Say What It's For",
                message="Add a short note to the \"Other\" charge so the client knows what it is.",
                field_errors={f"charges.{i}.note": "What is it for?"},
            )
        out.append(ChargeIn(kind=kind, amount=value, note=note))
    return out


def check_reading(booking: Booking, return_mileage: Optional[int]) -> int:
    if return_mileage is None:
        raise ValidationFailedError(
            title="Enter the Mileage",
            message="Type the car's mileage (km on the dashboard) as it came back.",
            field_errors={"return_mileage": "Required"},
        )
    reading = int(return_mileage)
    if reading < 0:
        raise ValidationFailedError(
            title="Check the Mileage",
            message="The mileage can't be below 0.",
            field_errors={"return_mileage": "0 or more"},
        )
    if booking.pickup_mileage is not None and reading < booking.pickup_mileage:
        raise ValidationFailedError(
            title="Check the Mileage",
            message=f"The car went out at {booking.pickup_mileage:,} km, so it can't come back with less.",
            field_errors={"return_mileage": f"At least {booking.pickup_mileage:,} km"},
        )
    return reading


async def active_charges(db: AsyncSession, booking: Booking) -> list[BookingCharge]:
    return list(
        (
            await db.execute(
                select(BookingCharge)
                .where(
                    BookingCharge.booking_id == booking.id,
                    BookingCharge.tenant_id == booking.tenant_id,
                    BookingCharge.status == ChargeStatus.active,
                )
                .order_by(BookingCharge.id)
            )
        ).scalars().all()
    )


def _split(deposit_paid: Decimal, charges: Decimal) -> tuple[Decimal, Decimal, Decimal]:
    """(deposit used for charges, deposit left to give back, charges billed on top)."""
    used = min(deposit_paid, charges)
    return used, deposit_paid - used, charges - used


async def quote(
    db: AsyncSession,
    booking: Booking,
    *,
    return_mileage: Optional[int],
    charges: list[ChargeIn],
) -> dict:
    """What checking in would do. Nothing is saved."""
    if booking.status not in (BookingStatus.active, BookingStatus.completed):
        raise BadRequestError(
            title="Trip Not Started",
            message="Only a car that went out on this trip can be checked in.",
        )
    if booking.checked_in_at is not None:
        raise BadRequestError(title="Already Checked In", message="This car was already checked in.")
    reading = check_reading(booking, return_mileage) if return_mileage is not None else None

    money = await booking_money(db, booking)
    dep = await live_invoice(db, booking, DEPOSIT)
    asked = Decimal(dep.amount_due or 0) if dep else ZERO
    paid = Decimal(dep.amount_paid or 0) if dep else ZERO
    total = sum((c.amount for c in charges), ZERO)
    used, back, extras = _split(paid, total)

    # The deposit keeps what covers the charges; the rest of the charges is billed.
    refund_after, owes_after = money.after(
        booking_charged=money.booking_charged - money.extras + extras, deposit_due=used
    )
    return {
        "currency_code": money.currency,
        "pickup_mileage": booking.pickup_mileage,
        "return_mileage": reading,
        "km_driven": (reading - booking.pickup_mileage)
        if reading is not None and booking.pickup_mileage is not None
        else None,
        "charges_total": total,
        "deposit_asked": asked,
        "deposit_paid": paid,
        "deposit_used": used,
        "deposit_back": back,
        "extras_billed": extras,
        "client_owes": owes_after,
        "refund_owed": refund_after,
        "returning": booking.status == BookingStatus.active,
    }


async def settle_charges(db: AsyncSession, booking: Booking) -> dict:
    """The deposit covers the charges; the rest of the charges goes on the extras
    invoice. Worked out from scratch every time (after check-in, adding or removing a charge)."""
    total = sum((Decimal(c.amount) for c in await active_charges(db, booking)), ZERO)
    dep = await live_invoice(db, booking, DEPOSIT, lock=True)
    paid = Decimal(dep.amount_paid or 0) if dep else ZERO
    used, back, extras = _split(paid, total)
    if dep is not None:
        set_amount(dep, used)

    bill = await live_invoice(db, booking, EXTRAS, lock=True)
    if extras > 0:
        if bill is None:
            bill = await new_invoice(db, booking, EXTRAS, extras, due=extras_due_date(), notes="Extra charges")
        else:
            set_amount(bill, extras)
    elif bill is not None:
        set_amount(bill, ZERO)
    await db.flush()
    return {"charges_total": total, "deposit_paid": paid, "deposit_used": used, "deposit_back": back, "extras_billed": extras}


def _headline(booking: Booking, done: dict, charges: list[ChargeIn], reading: int) -> str:
    cur = booking.currency_code or "KES"
    m = lambda n: money_text(cur, n)  # noqa: E731
    parts = [f"Back at {reading:,} km" + (
        f" ({reading - booking.pickup_mileage:,} km driven)." if booking.pickup_mileage is not None else "."
    )]
    if charges:
        listed = ", ".join(f"{c.label} {m(c.amount)}" for c in charges)
        parts.append(f"Extra charges {m(done['charges_total'])}: {listed}.")
    else:
        parts.append("No extra charges.")
    if done["deposit_paid"] > 0:
        if done["deposit_used"] > 0 and done["deposit_back"] > 0:
            parts.append(f"Deposit: {m(done['deposit_used'])} covers the charges, {m(done['deposit_back'])} to give back.")
        elif done["deposit_used"] > 0:
            parts.append(f"The {m(done['deposit_used'])} deposit covers the charges.")
        else:
            parts.append(f"The {m(done['deposit_back'])} deposit is to be given back.")
    if done["extras_billed"] > 0:
        parts.append(f"{m(done['extras_billed'])} billed to the client.")
    return " ".join(parts)


async def check_in(
    db: AsyncSession,
    booking: Booking,
    *,
    user_id: Optional[int],
    return_mileage: Optional[int],
    charges: list[ChargeIn],
    note: Optional[str],
) -> dict:
    """Check in a returned car (the trip is already completed). Flush only."""
    from app.services.activity_log import ActivityLogService

    if booking.status != BookingStatus.completed:
        raise BadRequestError(title="Trip Still Running", message="Return the car before checking it in.")
    if booking.checked_in_at is not None:
        raise BadRequestError(title="Already Checked In", message="This car was already checked in.")
    reading = check_reading(booking, return_mileage)

    vehicle = (
        await db.execute(
            select(Vehicle)
            .where(Vehicle.id == booking.vehicle_id, Vehicle.tenant_id == booking.tenant_id)
            .with_for_update()
        )
    ).scalars().first()
    if vehicle is not None:
        # The car may already be out again (checked in late): never lower its reading.
        vehicle.current_mileage = max(int(vehicle.current_mileage or 0), reading)
        if vehicle.status != VehicleStatus.rented:
            vehicle.mileage_due = False

    for c in charges:
        db.add(
            BookingCharge(
                tenant_id=booking.tenant_id,
                booking_id=booking.id,
                kind=ChargeKind(c.kind),
                amount=c.amount,
                note=c.note,
                added_by=user_id,
                created_by=user_id,
            )
        )
    await db.flush()

    booking.return_mileage = reading
    booking.checked_in_at = datetime.now(timezone.utc)
    booking.checked_in_by = user_id
    booking.check_in_note = (note or "").strip() or None
    await db.flush()
    done = await settle_charges(db, booking)

    await ActivityLogService.log(
        db=db,
        tenant_id=booking.tenant_id,
        user_id=user_id,
        action="booking_checked_in",
        label="Car Checked In",
        target_type="booking",
        target_id=booking.id,
        summary={
            "headline": _headline(booking, done, charges, reading),
            "note": booking.check_in_note,
            "booking_number": booking.booking_number,
        },
        details={
            "return_mileage": reading,
            "pickup_mileage": booking.pickup_mileage,
            "charges": [{"kind": c.kind, "amount": str(c.amount), "note": c.note} for c in charges],
            **{k: str(v) for k, v in done.items()},
        },
        priority=3,
    )
    return done
