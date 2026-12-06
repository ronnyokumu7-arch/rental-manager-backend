"""
Invoice → Booking synchronization.

When an operator edits an invoice total, propagate the gross booking total,
before any percentage discount, to the linked booking.

Rules:
  - booking.total_amount    ← invoice gross total (amount_due + discount_amount)
  - booking.manually_adjusted = True
  - booking.price_note      ← audit trail referencing the invoice
  - booking.computed_total is NEVER touched (engine truth stays immutable)

The caller commits atomically — this service only mutates in-memory state.
"""
from __future__ import annotations

from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.bookings import Booking
from app.models.invoices import Invoice


async def sync_invoice_to_booking(
    db: AsyncSession, invoice: Invoice,
) -> Booking | None:
    """
    Propagate the invoice gross total to the linked booking.total_amount.

    Args:
        db: Active async session (caller commits).
        invoice: Invoice instance whose amount_due was just updated.

    Returns:
        The mutated Booking, or None if the invoice has no linked booking.
    """
    if not invoice.booking_id:
        return None  # standalone invoice — nothing to sync

    stmt = select(Booking).where(Booking.id == invoice.booking_id)
    booking = (await db.execute(stmt)).scalars().first()
    if not booking:
        return None  # booking deleted — invoice survives for audit

    # ✅ Human override lands on the booking; engine snapshot stays immutable
    booking.total_amount = (
        invoice.amount_due + Decimal(invoice.discount_amount or 0)
        if Decimal(invoice.discount_percent or 0) > 0
        else invoice.amount_due
    )
    booking.manually_adjusted = True
    booking.price_note = f"Price adjusted via invoice {invoice.invoice_number}"

    return booking
