"""Security deposits: money the client pays up front and gets back at check-in,
less any extra charges (user decisions 2026-12-23).

- The amount comes from the car (vehicles.deposit_amount) when the booking is
  made; staff can change it on the booking until check-in.
- It is billed on its own invoice (invoice_kind "deposit"), made together with
  the booking invoice, so the client can pay it through the payment link.
- Deposit money is held, not income: at check-in the deposit invoice drops to
  what covers the extra charges, and the rest shows as owed back to the client
  (see app/services/checkin.py). Cancelling voids it like the other invoices.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import BadRequestError, ValidationFailedError
from app.models.bookings import Booking, BookingStatus
from app.models.invoices import Invoice, InvoiceStatus
from app.services.booking_money import DEPOSIT, EXTRAS
from app.services.number_generator import generate_invoice_number

ZERO = Decimal("0")
# Invoices that aren't the booking's price (skip them when looking for "the" invoice).
NOT_RENT = (DEPOSIT, EXTRAS)


def money_text(currency: str, amount: Decimal) -> str:
    return f"{currency} {Decimal(amount):,.2f}".replace(".00", "")


def status_for(invoice: Invoice) -> InvoiceStatus:
    """Paid / part paid / sent from the amounts (a draft stays a draft until it's asked for)."""
    paid = Decimal(invoice.amount_paid or 0)
    due = Decimal(invoice.amount_due or 0)
    if paid >= due:
        return InvoiceStatus.paid
    if paid > 0:
        return InvoiceStatus.partially_paid
    return InvoiceStatus.sent


def set_amount(invoice: Invoice, amount: Decimal) -> None:
    """Change what an invoice asks for. Nothing asked and nothing paid → void."""
    invoice.amount_due = Decimal(amount)
    paid = Decimal(invoice.amount_paid or 0)
    if invoice.amount_due <= 0 and paid <= 0:
        invoice.status = InvoiceStatus.void
        invoice.share_token = None
        return
    invoice.status = status_for(invoice)
    if invoice.status == InvoiceStatus.paid and not invoice.paid_at:
        invoice.paid_at = datetime.now(timezone.utc)


async def live_invoice(db: AsyncSession, booking: Booking, kind: str, *, lock: bool = False) -> Optional[Invoice]:
    stmt = (
        select(Invoice)
        .where(
            Invoice.booking_id == booking.id,
            Invoice.tenant_id == booking.tenant_id,
            Invoice.doc_type == "invoice",
            Invoice.invoice_kind == kind,
            Invoice.status != InvoiceStatus.void,
        )
        .order_by(Invoice.id.desc())
    )
    if lock:
        stmt = stmt.with_for_update()
    return (await db.execute(stmt)).scalars().first()


async def _has_rent_invoice(db: AsyncSession, booking: Booking) -> bool:
    return (
        await db.execute(
            select(Invoice.id).where(
                Invoice.booking_id == booking.id,
                Invoice.tenant_id == booking.tenant_id,
                Invoice.doc_type == "invoice",
                Invoice.invoice_kind.notin_(NOT_RENT),
                Invoice.status != InvoiceStatus.void,
            )
        )
    ).first() is not None


async def new_invoice(db: AsyncSession, booking: Booking, kind: str, amount: Decimal, *, due: datetime, notes: str) -> Invoice:
    from app.services.invoices import _ensure_share_token

    invoice = Invoice(
        tenant_id=booking.tenant_id,
        booking_id=booking.id,
        invoice_number=await generate_invoice_number(db, booking.tenant_id),
        status=InvoiceStatus.sent,
        doc_type="invoice",
        invoice_kind=kind,
        amount_due=Decimal(amount),
        amount_paid=ZERO,
        currency_code=booking.currency_code or "KES",
        due_date=due,
        notes=notes,
    )
    _ensure_share_token(invoice, days=30)
    db.add(invoice)
    await db.flush()
    return invoice


async def sync_deposit(db: AsyncSession, booking: Booking) -> Optional[Invoice]:
    """Make the deposit invoice ask for booking.deposit_amount. Flush only.

    Only before check-in, on a live booking that has its booking invoice (the
    deposit is asked for together with the price). Lowering it never goes
    below what's already paid (set_deposit checks that)."""
    if booking.checked_in_at is not None or booking.status == BookingStatus.cancelled:
        return None
    if not await _has_rent_invoice(db, booking):
        return None
    amount = Decimal(booking.deposit_amount or 0)
    invoice = await live_invoice(db, booking, DEPOSIT, lock=True)
    if invoice is None:
        if amount <= 0:
            return None
        due = booking.pickup_at or booking.start_date or datetime.now(timezone.utc)
        return await new_invoice(db, booking, DEPOSIT, amount, due=due, notes="Security deposit")
    if Decimal(invoice.amount_due or 0) != amount:
        set_amount(invoice, amount)
        await db.flush()
    return invoice


async def set_deposit(db: AsyncSession, booking: Booking, amount: Decimal) -> Optional[Invoice]:
    """Staff change the booking's deposit (before check-in). Flush only."""
    amount = Decimal(amount)
    if booking.status == BookingStatus.cancelled:
        raise BadRequestError(title="Booking Cancelled", message="A cancelled booking has no deposit to change.")
    if booking.checked_in_at is not None:
        raise BadRequestError(
            title="Already Checked In",
            message="The car is checked in, so the deposit is settled. Give money back with Record refund.",
        )
    if amount < 0:
        raise ValidationFailedError(
            title="Deposit Can't Be Negative",
            message="Enter 0 for no deposit, or the amount to ask for.",
            field_errors={"amount": "0 or more"},
        )
    invoice = await live_invoice(db, booking, DEPOSIT)
    paid = Decimal(invoice.amount_paid or 0) if invoice else ZERO
    if amount < paid:
        cur = booking.currency_code or "KES"
        raise ValidationFailedError(
            title="Less Than Already Paid",
            message=(
                f"The client already paid {money_text(cur, paid)} of the deposit. "
                "It's settled at check-in, where any money left goes back to them."
            ),
            field_errors={"amount": f"At least {money_text(cur, paid)}"},
        )
    booking.deposit_amount = amount
    await db.flush()
    return await sync_deposit(db, booking)


def extras_due_date() -> datetime:
    return datetime.now(timezone.utc) + timedelta(days=2)
