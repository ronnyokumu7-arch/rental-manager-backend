"""The agency decides how much of an overpayment goes back to the client.

Nothing is refunded automatically. When a change leaves the client having paid
more than the booking now costs (shorter dates, a cancellation), staff choose:
  - no refund        → the whole overpayment is kept;
  - refund it all    → it all shows as owed back until the refund is recorded;
  - a custom amount  → that much is owed back, the rest is kept.
What is kept is saved as a refund row of kind "kept" (no money moves), with the
reason and who decided, and can be undone like any refund.
"""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
from typing import Optional

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ValidationFailedError
from app.models.bookings import Booking
from app.models.refunds import Refund, RefundKind, RefundStatus


def money_text(currency: str, amount: Decimal) -> str:
    return f"{currency} {Decimal(amount):,.2f}".replace(".00", "")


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
    row = Refund(
        tenant_id=booking.tenant_id,
        booking_id=booking.id,
        kind=RefundKind.kept,
        amount=amount,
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
