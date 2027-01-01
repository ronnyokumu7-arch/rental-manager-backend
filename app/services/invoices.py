"""
Invoice and legacy booking-quotation helpers.

Invoice totals start from the booking snapshot. A total set by hand is what the
client pays, as typed: a lower one records the difference as a discount, a higher
one has no discount. Either way the booking keeps its original price and daily rate.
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
from app.core.money import whole
from app.models.bookings import Booking
from app.models.invoices import Invoice, InvoiceStatus
from app.services import contract_versions
from app.services.invoice_sync import note_price_change
from app.services.number_generator import generate_invoice_number

# Quotation public link validity (days)
QUOTATION_VALID_DAYS = 7
CENT = Decimal("0.01")
PERCENT_QUANTUM = Decimal("0.000001")
OPEN_INVOICE_STATUSES = {
    InvoiceStatus.draft,
    InvoiceStatus.sent,
    InvoiceStatus.partially_paid,
    InvoiceStatus.overdue,
}


def restatus_after_price_change(invoice: Invoice) -> None:
    """An open invoice whose total just changed reads what its money says now: a
    discount that brings the total down to what was already paid makes it paid, and
    a total raised above what was paid makes it part paid again. Only open invoices:
    paid and void ones can't change price. A draft nobody has paid stays a draft;
    an overdue one still short of its total stays overdue."""
    if invoice.status not in OPEN_INVOICE_STATUSES:
        return
    paid = Decimal(invoice.amount_paid or 0)
    due = Decimal(invoice.amount_due or 0)
    if due > 0 and paid >= due:
        invoice.status = InvoiceStatus.paid
        invoice.paid_at = invoice.paid_at or datetime.now(timezone.utc)
    elif paid > 0 and invoice.status != InvoiceStatus.overdue:
        invoice.status = InvoiceStatus.partially_paid


def calculate_invoice_discount(
    gross_total: Decimal,
    discount_percent: Decimal,
) -> tuple[Decimal, Decimal]:
    """Return the discounted amount due (whole shillings) and the discount amount."""
    gross_total = Decimal(gross_total).quantize(CENT, rounding=ROUND_HALF_UP)
    discount_percent = Decimal(discount_percent)
    if discount_percent < 0 or discount_percent > 100:
        raise ValueError("discount_percent must be between 0 and 100")

    if discount_percent == 0:
        return gross_total, Decimal("0.00")
    amount_due = min(gross_total, whole(gross_total - gross_total * discount_percent / Decimal("100")))
    return amount_due, gross_total - amount_due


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


def original_total(invoice: Invoice, booking: Optional[Booking]) -> Decimal:
    """The price before any change made on the invoice. For the booking's own invoice
    that is the booking's price; any other invoice only knows its own amounts."""
    if booking is not None and (invoice.invoice_kind or "booking") == "booking":
        return Decimal(booking.total_amount or 0)
    return Decimal(invoice.amount_due or 0) + Decimal(invoice.discount_amount or 0)


def requested_total(
    original: Decimal,
    *,
    new_total: Optional[Decimal] = None,
    discount_percent: Optional[Decimal] = None,
    discount_amount: Optional[Decimal] = None,
) -> Optional[Decimal]:
    """The one total someone asked for, however they put it: a new total, a percentage
    off (of the new total when both are given), or an amount off. None: no price asked."""
    base = original if new_total is None else Decimal(new_total)
    if discount_percent is not None:
        return calculate_invoice_discount(base, discount_percent)[0]
    if new_total is not None:
        return base
    if discount_amount is not None:
        return base - Decimal(discount_amount)
    return None


def set_invoice_total(
    invoice: Invoice, booking: Optional[Booking], total: Decimal, reason: Optional[str] = None,
    *, below_paid_ok: bool = False,
) -> None:
    """Make `total` what this invoice charges. The only place a price is changed by hand.

    Lower than the original price: the difference is a discount. Higher: no discount,
    the breakdowns show it as a price adjustment. The booking's price and daily rate
    are never touched. Deposits, extra charges and fees have no discounts.

    below_paid_ok: only for giving money back (app/routers/refunds.py give_back), where
    the refund recorded in the same save pays back what the lower total leaves overpaid."""
    if total < 0 or (total < Decimal(invoice.amount_paid or 0) and not below_paid_ok):
        raise BadRequestError(
            title="Discount Exceeds Balance",
            message="The adjusted invoice total cannot be lower than the amount already paid.",
        )
    if (invoice.invoice_kind or "booking") not in ("booking", "extension"):
        invoice.amount_due = total
        return
    original = original_total(invoice, booking)
    invoice.amount_due, invoice.discount_amount, invoice.discount_percent = calculate_invoice_adjustment(
        original, total
    )
    invoice.discount_reason = (reason or None) if invoice.discount_amount > 0 else None
    if booking is not None and (invoice.invoice_kind or "booking") == "booking":
        note_price_change(booking, invoice, original)


def apply_booking_change_to_invoice(
    invoice: Invoice,
    booking_total: Decimal,
    delta: Decimal,
) -> None:
    """Apply a booking price delta without rewriting settled invoice history."""
    if invoice.status not in OPEN_INVOICE_STATUSES:
        raise BadRequestError(
            title="Invoice Locked",
            message="Only unpaid or partially paid invoices can be changed with a booking.",
        )

    adjusted_total = Decimal(invoice.amount_due or 0) + Decimal(delta)
    if adjusted_total < 0:
        raise BadRequestError(
            title="Invalid Invoice Total",
            message="This booking change would reduce the invoice below zero.",
        )
    if invoice.invoice_kind == "extension":
        gross_total = adjusted_total + Decimal(invoice.discount_amount or 0)
    else:
        gross_total = Decimal(booking_total)

    amount_due, discount_amount, discount_percent = calculate_invoice_adjustment(
        gross_total,
        adjusted_total,
    )
    if amount_due < Decimal(invoice.amount_paid or 0):
        raise BadRequestError(
            title="Change Exceeds Invoice Balance",
            message="This booking change would reduce the invoice below the amount already paid.",
        )

    invoice.amount_due = amount_due
    invoice.discount_amount = discount_amount
    invoice.discount_percent = discount_percent
    if discount_amount == 0:
        invoice.discount_reason = None


def _lower_invoice(invoice: Invoice, cut: Decimal, now: datetime) -> bool:
    """Lower an invoice by `cut` for a shorter booking. It may drop below what was
    paid: the difference is then owed back to the client (booking_money). Any
    discount keeps its amount. Returns True when the invoice became void."""
    new_due = (Decimal(invoice.amount_due or 0) - cut).quantize(CENT, rounding=ROUND_HALF_UP)
    discount = Decimal(invoice.discount_amount or 0)
    invoice.amount_due, invoice.discount_amount, invoice.discount_percent = calculate_invoice_adjustment(
        new_due + discount, new_due
    )
    paid = Decimal(invoice.amount_paid or 0)
    if new_due == 0 and paid == 0:
        invoice.status = InvoiceStatus.void
        invoice.share_token = None          # its payment link stops
        return True
    if paid >= new_due:
        invoice.status = InvoiceStatus.paid
        invoice.paid_at = invoice.paid_at or now
    return False


def _raise_invoice(invoice: Invoice, add: Decimal) -> None:
    """Raise an overpaid invoice back up (the client's extra money pays for added days)."""
    new_due = (Decimal(invoice.amount_due or 0) + add).quantize(CENT, rounding=ROUND_HALF_UP)
    discount = Decimal(invoice.discount_amount or 0)
    invoice.amount_due, invoice.discount_amount, invoice.discount_percent = calculate_invoice_adjustment(
        new_due + discount, new_due
    )


async def match_invoices_to_change(
    booking: Booking,
    db: AsyncSession,
    delta: Decimal,
    *,
    credit: Decimal = Decimal("0"),
    note: Optional[str] = None,
) -> dict:
    """Make the booking's invoices follow a price change (booking.total_amount is
    already the new price). Flush-only.

    Shorter (delta < 0): unpaid amounts are lowered first, then paid invoices,
      newest first. An invoice may end below what was paid → money owed back.
      An unpaid invoice lowered to 0 is voided.
    Longer (delta > 0): first uses `credit` (money the client is owed back) by
      raising overpaid invoices; the rest goes on an open invoice, or a new
      "extra days" invoice when everything is paid.
    No real invoice yet: a live quotation takes the new price (it becomes the
      invoice when accepted); with no quotation either, the invoice is made now.
    """
    delta = Decimal(delta)
    now = datetime.now(timezone.utc)
    docs = (
        await db.execute(
            select(Invoice)
            .where(
                Invoice.booking_id == booking.id,
                Invoice.tenant_id == booking.tenant_id,
                Invoice.status != InvoiceStatus.void,
            )
            .order_by(Invoice.created_at.desc(), Invoice.id.desc())
            .with_for_update()
        )
    ).scalars().all()
    # The booking's price only: the deposit and extra charges don't follow its dates.
    real = [inv for inv in docs if inv.doc_type == "invoice" and inv.invoice_kind not in ("deposit", "extras")]
    quotes = [inv for inv in docs if inv.doc_type == "quotation"]
    out: dict = {"lowered": [], "raised": [], "voided": [], "extension_invoice": None, "quotation": None}

    if not real:
        if quotes:
            quotes[0].amount_due = booking.total_amount
            out["quotation"] = quotes[0].id
        else:
            out["created"] = (await ensure_invoice_for_booking(booking, db)).id
        return out

    if delta < 0:
        remaining = -delta
        # 1) unpaid amounts first
        for inv in real:
            unpaid = max(Decimal(0), Decimal(inv.amount_due or 0) - Decimal(inv.amount_paid or 0))
            cut = min(remaining, unpaid)
            if cut > 0:
                if _lower_invoice(inv, cut, now):
                    out["voided"].append(inv.id)
                else:
                    out["lowered"].append(inv.id)
                remaining -= cut
        # 2) then what was paid (becomes money owed back)
        for inv in real:
            if remaining <= 0:
                break
            if inv.status == InvoiceStatus.void:
                continue
            cut = min(remaining, Decimal(inv.amount_due or 0))
            if cut > 0:
                if _lower_invoice(inv, cut, now):
                    out["voided"].append(inv.id)
                elif inv.id not in out["lowered"]:
                    out["lowered"].append(inv.id)
                remaining -= cut
        return out

    if delta > 0:
        remaining = delta
        absorb = min(remaining, max(Decimal(0), Decimal(credit)))
        for inv in real:
            if absorb <= 0:
                break
            over = Decimal(inv.amount_paid or 0) - Decimal(inv.amount_due or 0)
            add = min(absorb, over)
            if add > 0:
                _raise_invoice(inv, add)
                out["raised"].append(inv.id)
                absorb -= add
                remaining -= add
        if remaining > 0:
            open_invoice = next((inv for inv in real if inv.status in OPEN_INVOICE_STATUSES), None)
            if open_invoice:
                apply_booking_change_to_invoice(open_invoice, booking.total_amount, remaining)
                open_invoice.due_date = booking.end_date
                out["raised"].append(open_invoice.id)
            else:
                out["extension_invoice"] = (await create_extension_invoice(booking, db, remaining, note=note)).id
    return out


async def create_extension_invoice(
    booking: Booking,
    db: AsyncSession,
    amount: Decimal,
    *,
    note: Optional[str] = None,
) -> Invoice:
    """Create a separate invoice for a positive extension after prior invoices were paid.
    `note` says what it is for when it isn't more days (an edit: "Delivery fee added")."""
    amount = Decimal(amount).quantize(CENT, rounding=ROUND_HALF_UP)
    if amount <= 0:
        raise ValueError("An extension invoice requires a positive amount")

    invoice = Invoice(
        tenant_id=booking.tenant_id,
        booking_id=booking.id,
        invoice_number=await generate_invoice_number(db, booking.tenant_id),
        status=InvoiceStatus.draft,
        doc_type="invoice",
        invoice_kind="extension",
        amount_due=amount,
        amount_paid=Decimal("0"),
        currency_code=booking.currency_code or "KES",
        due_date=booking.end_date,
        notes=note or "Additional rental charge for booking extension",
    )
    db.add(invoice)
    await db.flush()
    return invoice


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
    user_id: Optional[int] = None,
) -> Invoice:
    """
    Create or update an invoice for a booking.

    A new total covers the whole booking, delivery and other charges included. It
    never changes the booking's own price or daily rate (see set_invoice_total).
    When the price changes after the client signed, the signed contract is kept
    and a new version goes out with the new price.
    """
    before = await contract_versions.price_before(db, booking)
    existing_stmt = (
        select(Invoice)
        .where(
            Invoice.booking_id == booking.id,
            Invoice.doc_type == "invoice",
            Invoice.invoice_kind.notin_(("deposit", "extras")),
        )
        .order_by(Invoice.created_at.desc())
        .with_for_update()
    )
    existing_result = await db.execute(existing_stmt)
    booking_invoices = existing_result.scalars().all()
    existing_invoice = next(
        (invoice for invoice in booking_invoices if invoice.status in OPEN_INVOICE_STATUSES),
        None,
    )

    if existing_invoice is None and booking_invoices:
        raise BadRequestError(
            title="Invoice Locked",
            message="A paid or void invoice cannot be regenerated. A booking extension creates a separate invoice.",
        )

    if existing_invoice:
        new_total = requested_total(
            original_total(existing_invoice, booking),
            new_total=adjusted_total if adjusted_total is not None else custom_amount,
            discount_percent=None if adjusted_total is not None else discount_percent,
            discount_amount=discount_amount,
        )
        if new_total is not None:
            set_invoice_total(existing_invoice, booking, new_total, discount_reason)
        elif discount_reason is not None and Decimal(existing_invoice.discount_amount or 0) > 0:
            existing_invoice.discount_reason = discount_reason or None
        if custom_currency is not None:
            existing_invoice.currency_code = custom_currency
        if due_date_override is not None:
            existing_invoice.due_date = due_date_override
        if notes is not None:
            existing_invoice.notes = notes
        restatus_after_price_change(existing_invoice)

        await contract_versions.retire_if_price_changed(db, booking, before, user_id=user_id)
        await db.commit()
        await db.refresh(existing_invoice)
        return existing_invoice

    invoice_number = await generate_invoice_number(db, booking.tenant_id)

    db_invoice = Invoice(
        tenant_id=booking.tenant_id,
        booking_id=booking.id,
        invoice_number=invoice_number,
        status=InvoiceStatus.draft,
        invoice_kind="booking",
        amount_due=booking.total_amount,
        amount_paid=Decimal("0"),
        currency_code=custom_currency or booking.currency_code or "KES",
        discount_amount=Decimal("0"),
        discount_percent=Decimal("0"),
        due_date=due_date_override or booking.end_date,
        notes=notes,
    )
    new_total = requested_total(
        Decimal(booking.total_amount),
        new_total=adjusted_total if adjusted_total is not None else custom_amount,
        discount_percent=None if adjusted_total is not None else discount_percent,
        discount_amount=discount_amount,
    )
    if new_total is not None:
        set_invoice_total(db_invoice, booking, new_total, discount_reason)
    db.add(db_invoice)
    await db.flush()
    await _sync_deposit(db, booking)
    await contract_versions.retire_if_price_changed(db, booking, before, user_id=user_id)

    await db.commit()
    await db.refresh(db_invoice)
    return db_invoice


async def ensure_invoice_for_booking(
    booking: Booking,
    db: AsyncSession,
    *,
    notes: Optional[str] = None,
) -> Invoice:
    """Create the initial booking invoice once, without committing the caller's transaction."""
    result = await db.execute(
        select(Invoice)
        .where(
            Invoice.booking_id == booking.id,
            Invoice.doc_type == "invoice",
            Invoice.invoice_kind == "booking",
        )
        .order_by(Invoice.created_at.desc())
    )
    existing = result.scalars().first()
    if existing:
        return existing

    invoice = Invoice(
        tenant_id=booking.tenant_id,
        booking_id=booking.id,
        invoice_number=await generate_invoice_number(db, booking.tenant_id),
        status=InvoiceStatus.draft,
        doc_type="invoice",
        invoice_kind="booking",
        amount_due=booking.total_amount,
        amount_paid=Decimal("0"),
        currency_code=booking.currency_code or "KES",
        due_date=booking.end_date,
        notes=notes,
    )
    _ensure_share_token(invoice, days=30)
    db.add(invoice)
    await db.flush()
    await _sync_deposit(db, booking)
    return invoice


async def _sync_deposit(db: AsyncSession, booking: Booking) -> None:
    """The deposit is asked for together with the booking invoice."""
    from app.services.deposits import sync_deposit

    await sync_deposit(db, booking)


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
    await _sync_deposit(db, booking)
    return quotation
