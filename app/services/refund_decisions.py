"""The agency decides how much of an overpayment goes back to the client.

Nothing is refunded automatically. When a change leaves the client having paid
more than the booking now costs (shorter dates, a cancellation), staff choose:
  - no refund        → the whole overpayment is kept;
  - refund it all    → it all shows as owed back until the refund is recorded;
  - a custom amount  → that much is owed back, the rest is kept.
What is kept is saved as a refund row of kind "kept" (no money moves), with the
reason and who decided, and can be undone like any refund.

Which pot a row comes from (deposit_part, for earnings): money owed back can be
overpaid booking money, deposit money held beyond what it covers, or both. A
refund paid back goes against the deposit first (the client's held money goes
home first); a decision to keep goes against the booking first (keeping is
about overpaid rent: shorter dates, a cancellation). Either way the totals end
up the same once everything is settled; only the day each part counts differs.
"""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
from typing import Optional

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ValidationFailedError
from app.models.bookings import Booking
from app.models.refunds import Refund, RefundKind, RefundStatus


def money_text(currency: str, amount: Decimal) -> str:
    return f"{currency} {Decimal(amount):,.2f}".replace(".00", "")


ZERO = Decimal(0)


def split_deposit_part(money, settled_total: Decimal, settled_deposit: Decimal, amount: Decimal, kind: RefundKind) -> Decimal:
    """How much of a new `amount` of kind `kind` is deposit money.

    money: the booking's BookingMoney now. settled_*: the booking's completed refund
    rows so far (all of them, and their deposit parts)."""
    amount = Decimal(amount)
    b = money.booking_charged - money.booking_received      # above 0: owed on the booking
    d = money.deposit_asked - money.deposit_received        # below 0: deposit held beyond what it covers
    booking_back = max(ZERO, -b)
    deposit_back = max(ZERO, -d - max(ZERO, b))
    deposit_left = max(ZERO, deposit_back - Decimal(settled_deposit))
    booking_left = max(ZERO, booking_back - (Decimal(settled_total) - Decimal(settled_deposit)))
    if kind == RefundKind.paid:
        return min(amount, deposit_left)
    return min(max(ZERO, amount - booking_left), deposit_left)


async def deposit_part_for(db: AsyncSession, booking: Booking, amount: Decimal, kind: RefundKind, money=None) -> Decimal:
    """split_deposit_part() for this booking, read from the database. The caller must
    have flushed any invoice changes first (sessions here don't flush by themselves)."""
    from app.services.booking_money import booking_money

    if money is None:
        money = await booking_money(db, booking)
    total, deposit = (
        await db.execute(
            select(func.coalesce(func.sum(Refund.amount), 0), func.coalesce(func.sum(Refund.deposit_part), 0)).where(
                Refund.booking_id == booking.id,
                Refund.tenant_id == booking.tenant_id,
                Refund.status == RefundStatus.completed,
            )
        )
    ).one()
    return split_deposit_part(money, Decimal(total), Decimal(deposit), amount, kind)


def check_choice(overpaid: Decimal, refund: Optional[Decimal], currency: str) -> Decimal:
    """How much is kept, given the overpayment and the chosen refund.
    Raises when a choice is needed but missing, or out of range."""
    overpaid = max(Decimal(0), Decimal(overpaid))
    if overpaid <= 0:
        return Decimal(0)                       # nothing to decide
    if refund is None:
        raise ValidationFailedError(
            title="Choose a Refund",
            message=(
                f"The client has paid {money_text(currency, overpaid)} more than this booking now costs. "
                "Choose how much to give back: nothing, all of it, or a custom amount."
            ),
            field_errors={"refund": "Choose how much to refund"},
        )
    refund = Decimal(refund)
    if refund < 0 or refund > overpaid:
        raise ValidationFailedError(
            title="Refund Out of Range",
            message=f"The refund must be between 0 and the {money_text(currency, overpaid)} the client overpaid.",
            field_errors={"refund": f"0 to {money_text(currency, overpaid)}"},
        )
    return overpaid - refund


async def keep_overpaid(
    db: AsyncSession,
    booking: Booking,
    amount: Decimal,
    *,
    reason: str,
    user_id: Optional[int],
) -> Optional[Refund]:
    """Record that the agency keeps `amount` of the overpayment (no refund). Flush-only."""
    amount = Decimal(amount)
    if amount <= 0:
        return None
    deposit_part = await deposit_part_for(db, booking, amount, RefundKind.kept)
    row = Refund(
        tenant_id=booking.tenant_id,
        booking_id=booking.id,
        kind=RefundKind.kept,
        amount=amount,
        deposit_part=deposit_part,
        currency_code=booking.currency_code or "KES",
        method=None,
        reason=(reason or "Kept, no refund")[:300],
        status=RefundStatus.completed,
        paid_at=datetime.now(timezone.utc),
        recorded_by=user_id,
        created_by=user_id,
    )
    db.add(row)
    await db.flush()
    return row
