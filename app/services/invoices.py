"""
Invoice and legacy booking-quotation helpers.

Invoice totals start from the booking snapshot. Percentage discounts are
applied to the full booking total without changing its rental rate.
Legacy quotation helpers remain for already-shared booking quotation links;
new quotations use their standalone model.
"""
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
from typing import Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import BadRequestError
from app.models.bookings import Booking
from app.models.invoices import Invoice, InvoiceStatus
from app.services.number_generator import generate_invoice_number

# Quotation public link validity (days)
QUOTATION_VALID_DAYS = 7
CENT = Decimal("0.01")
PERCENT_QUANTUM = Decimal("0.000001")


def calculate_invoice_discount(
    gross_total: Decimal,
    discount_percent: Decimal,
) -> tuple[Decimal, Decimal]:
    """Return the discounted amount due and the rounded discount amount."""
    gross_total = Decimal(gross_total).quantize(CENT, rounding=ROUND_HALF_UP)
    discount_percent = Decimal(discount_percent)
    if discount_percent < 0 or discount_percent > 100:
        raise ValueError("discount_percent must be between 0 and 100")

    discount_amount = (
        gross_total * discount_percent / Decimal("100")
    ).quantize(CENT, rounding=ROUND_HALF_UP)
    return gross_total - discount_amount, discount_amount


def calculate_invoice_adjustment(
    gross_total: Decimal,
    adjusted_total: Decimal,
) -> tuple[Decimal, Decimal, Decimal]:
    """Return adjusted due, exact discount amount, and its derived percentage."""
    gross_total = Decimal(gross_total).quantize(CENT, rounding=ROUND_HALF_UP)
    adjusted_total = Decimal(adjusted_total).quantize(CENT, rounding=ROUND_HALF_UP)
    if adjusted_total < 0:
        raise ValueError("adjusted_total must not be negative")

    discount_amount = max(Decimal("0.00"), gross_total - adjusted_total)
    discount_percent = (
        (discount_amount / gross_total * Decimal("100")).quantize(
            PERCENT_QUANTUM,
            rounding=ROUND_HALF_UP,
        )
        if gross_total > 0
        else Decimal("0.000000")
    )
    return adjusted_total, discount_amount, discount_percent


def _rental_start(booking: Booking) -> datetime:
    """Exact pickup time, falling back to start_date."""
    return booking.pickup_at or booking.start_date


def _ensure_share_token(invoice: Invoice, days: int = QUOTATION_VALID_DAYS) -> None:
    now = datetime.now(timezone.utc)
    if not invoice.share_token or (
        invoice.share_token_expires_at and invoice.share_token_expires_at < now
    ):
        invoice.share_token = str(uuid.uuid4())
        invoice.share_token_expires_at = now + timedelta(days=days)


# =============================================================================
# Manual invoice generation
# =============================================================================
async def create_invoice_for_booking(
    booking: Booking,
    db: AsyncSession,
    custom_amount: Optional[Decimal] = None,
    adjusted_total: Optional[Decimal] = None,
    custom_currency: Optional[str] = None,
    discount_amount: Optional[Decimal] = None,
    discount_percent: Optional[Decimal] = None,
    discount_reason: Optional[str] = None,
    due_date_override: Optional[datetime] = None,
    notes: Optional[str] = None,
) -> Invoice:
    """
    Create or update an invoice for a booking.

    The percentage discount is applied to the full booking total, including
    delivery and other charges. It never changes the booking's daily rate.
    """
    existing_stmt = select(Invoice).where(Invoice.booking_id == booking.id, Invoice.doc_type == "invoice")
    existing_result = await db.execute(existing_stmt)
    existing_invoice = existing_result.scalars().first()

    if existing_invoice:
        if adjusted_total is not None:
            if existing_invoice.status in (InvoiceStatus.paid, InvoiceStatus.void):
                raise BadRequestError(
                    title="Invoice Locked",
                    message=f"Cannot modify the pricing of a {existing_invoice.status.value} invoice.",
                )
            amount_due, calculated_discount, calculated_percent = calculate_invoice_adjustment(
                booking.total_amount,
                adjusted_total,
            )
            if amount_due < Decimal(existing_invoice.amount_paid or 0):
                raise BadRequestError(
                    title="Discount Exceeds Balance",
                    message="The adjusted invoice total cannot be lower than the amount already paid.",
                )
            existing_invoice.amount_due = amount_due
            existing_invoice.discount_amount = calculated_discount
            existing_invoice.discount_percent = calculated_percent
            existing_invoice.discount_reason = (
                discount_reason if calculated_discount > 0 and discount_reason else None
            )
        elif discount_percent is not None:
            if existing_invoice.status in (InvoiceStatus.paid, InvoiceStatus.void):
                raise BadRequestError(
                    title="Invoice Locked",
                    message=f"Cannot modify the pricing of a {existing_invoice.status.value} invoice.",
                )
            gross_total = Decimal(
                custom_amount if custom_amount is not None else booking.total_amount
            )
            amount_due, calculated_discount = calculate_invoice_discount(
                gross_total, discount_percent
            )
            if amount_due < Decimal(existing_invoice.amount_paid or 0):
                raise BadRequestError(
                    title="Discount Exceeds Balance",
                    message="The discount cannot reduce the invoice below the amount already paid.",
                )
            existing_invoice.amount_due = amount_due
            existing_invoice.discount_amount = calculated_discount
            existing_invoice.discount_percent = discount_percent
        elif custom_amount is not None:
            existing_invoice.amount_due = custom_amount
        if custom_currency is not None:
            existing_invoice.currency_code = custom_currency
        if discount_amount is not None and discount_percent is None:
            existing_invoice.discount_amount = discount_amount
        if adjusted_total is None and discount_reason is not None:
            existing_invoice.discount_reason = discount_reason
        if due_date_override is not None:
            existing_invoice.due_date = due_date_override
        if notes is not None:
            existing_invoice.notes = notes

        await db.commit()
        await db.refresh(existing_invoice)
        return existing_invoice

    invoice_number = await generate_invoice_number(db, booking.tenant_id)

    gross_total = Decimal(custom_amount if custom_amount is not None else booking.total_amount)
    if adjusted_total is not None:
        final_amount, effective_discount, effective_percent = calculate_invoice_adjustment(
            booking.total_amount,
            adjusted_total,
        )
    elif discount_percent is not None:
        final_amount, effective_discount = calculate_invoice_discount(
            gross_total, discount_percent
        )
        effective_percent = discount_percent
    else:
        final_amount = gross_total
        effective_discount = discount_amount or Decimal("0")
        effective_percent = Decimal("0")

    final_currency = custom_currency or booking.currency_code or "KES"
    effective_reason = (
        discount_reason
        if adjusted_total is None or effective_discount > 0
        else None
    )

    db_invoice = Invoice(
        tenant_id=booking.tenant_id,
        booking_id=booking.id,
        invoice_number=invoice_number,
        status=InvoiceStatus.draft,
        amount_due=final_amount,
        amount_paid=Decimal("0"),
        currency_code=final_currency,
        discount_amount=effective_discount,
        discount_percent=effective_percent,
        discount_reason=effective_reason,
        due_date=due_date_override or booking.end_date,
        notes=notes,
    )
    db.add(db_invoice)

    await db.commit()
    await db.refresh(db_invoice)
    return db_invoice


# =============================================================================
# ✅ LIFECYCLE: Quotation pipeline (flush-only — caller commits atomically)
# =============================================================================
async def get_booking_quotation(db: AsyncSession, booking_id: int) -> Optional[Invoice]:
    """Return the booking's live quotation (doc_type=quotation), if any."""
    stmt = (
        select(Invoice)
        .where(Invoice.booking_id == booking_id, Invoice.doc_type == "quotation")
        .order_by(Invoice.created_at.desc())
    )
    return (await db.execute(stmt)).scalars().first()


async def create_quotation_for_booking(
    booking: Booking,
    db: AsyncSession,
    notes: Optional[str] = None,
) -> Invoice:
    """
    ✅ AUTO-CALLED on booking create. Creates the price offer the client accepts.

    - doc_type=quotation, status=sent (shareable immediately)
    - due_date = rental start (tentative; becomes the real due date on morph)
    - share_token generated so the public link is ready to send
    - Idempotent: returns the existing quotation if one already exists
    - FLUSH only — the caller (booking create) commits atomically
    """
    existing = await get_booking_quotation(db, booking.id)
    if existing:
        return existing

    invoice_number = await generate_invoice_number(db, booking.tenant_id)

    quotation = Invoice(
        tenant_id=booking.tenant_id,
        booking_id=booking.id,
        invoice_number=invoice_number,
        doc_type="quotation",
        status=InvoiceStatus.sent,
        amount_due=booking.total_amount,
        amount_paid=Decimal("0"),
        currency_code=booking.currency_code or "KES",
        discount_amount=Decimal("0"),
        due_date=_rental_start(booking),
        notes=notes,
    )
    _ensure_share_token(quotation)
    db.add(quotation)
    await db.flush()      # caller commits
    return quotation


async def morph_quotation_to_invoice(
    booking: Booking,
    db: AsyncSession,
) -> Optional[Invoice]:
    """
    ✅ CALLED on client accept. The quotation becomes the payable invoice.

    - doc_type: quotation → invoice
    - due_date = rental start (the initial payment due date)
    - amount re-synced from booking.total_amount (human adjustments included)
    - FLUSH only — the caller (accept flow) commits atomically
    Returns None if no quotation exists (nothing to morph).
    """
    quotation = await get_booking_quotation(db, booking.id)
    if not quotation:
        return None

    quotation.doc_type = "invoice"
    quotation.due_date = _rental_start(booking)
    quotation.amount_due = booking.total_amount
    if quotation.status == InvoiceStatus.draft:
        quotation.status = InvoiceStatus.sent
    _ensure_share_token(quotation)

    await db.flush()      # caller commits
    return quotation
