"""Guided cancel: what a cancellation costs, and what happens to the money.

1. The agency's rules (tenant_profiles, defaults = the default contract wording):
     - the client cancels at least `cancel_free_hours` before pickup → free
     - later than that → `cancel_late_fee_days` days' rental (never more than the booking)
     - no-show → `no_show_fee_percent` % of the booking
     - the agency cancels, or the booking expired unpaid → free (all money goes back)
2. Staff see the suggested fee and may change it (0 up to the booking's price).
3. Settling: the booking's charge becomes the fee.
     - fee 0 → every invoice and quotation is voided (their links stop taking
       payments). Money already paid stays recorded on them.
     - fee > 0 → the invoice holding the most money carries the fee; the others
       are voided. If there's no invoice yet, a "cancellation" invoice is made.
     - an unsigned contract is voided (its signing link stops); one the client
       signed is kept as the record of what was agreed.
   What is owed back (or still owed by the client) then follows by itself from
   app/services/booking_money.py: refunds are recorded separately, never here.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import ROUND_HALF_UP, Decimal
from typing import Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.bookings import Booking, CancellationReason
from app.models.contracts import Contract, ContractStatus
from app.models.invoices import Invoice, InvoiceStatus
from app.models.tenant_profile import TenantProfile
from app.services.booking_money import booking_money
from app.services.number_generator import generate_invoice_number

CENT = Decimal("0.01")
ZERO = Decimal("0")


@dataclass
class CancelRules:
    free_hours: int = 24
    late_fee_days: Decimal = Decimal("1")
    no_show_percent: int = 100


async def rules_for(db: AsyncSession, tenant_id: int) -> CancelRules:
    profile = (
        await db.execute(select(TenantProfile).where(TenantProfile.tenant_id == tenant_id))
    ).scalars().first()
    if not profile:
        return CancelRules()
    return CancelRules(
        free_hours=int(profile.cancel_free_hours if profile.cancel_free_hours is not None else 24),
        late_fee_days=Decimal(profile.cancel_late_fee_days if profile.cancel_late_fee_days is not None else 1),
        no_show_percent=int(profile.no_show_fee_percent if profile.no_show_fee_percent is not None else 100),
    )


def pickup_time(booking: Booking) -> datetime:
    return booking.pickup_at or booking.start_date


def daily_rate(booking: Booking) -> Decimal:
    if booking.daily_rate:
        return Decimal(booking.daily_rate)
    days = booking.billable_days or max(1, (booking.end_date - booking.start_date).days)
    return Decimal(booking.total_amount or 0) / Decimal(days)


def _money(currency: str, amount: Decimal) -> str:
    return f"{currency} {amount:,.2f}".replace(".00", "")


def _hours_text(hours: float) -> str:
    if hours >= 48:
        return f"{int(hours // 24)} days"
    if hours >= 1:
        whole = int(hours)
        return f"{whole} hour{'s' if whole != 1 else ''}"
    return "less than an hour"


@dataclass
class FeeSuggestion:
    reason: str
    fee: Decimal
    rule: str


def suggest_fee(
    booking: Booking, reason: CancellationReason, rules: CancelRules, charged: Decimal, now: datetime
) -> FeeSuggestion:
    currency = booking.currency_code or "KES"
    if reason == CancellationReason.agency_cancelled:
        return FeeSuggestion(reason.value, ZERO, "You're cancelling, so there's no cancellation fee.")
    if reason == CancellationReason.expired_unpaid:
        return FeeSuggestion(reason.value, ZERO, "Cancelled for not paying in time: nothing to charge.")
    if reason == CancellationReason.no_show:
        fee = (charged * Decimal(rules.no_show_percent) / 100).quantize(CENT, rounding=ROUND_HALF_UP)
        rule = (
            "A no-show pays the whole booking."
            if rules.no_show_percent >= 100
            else f"A no-show pays {rules.no_show_percent}% of the booking."
        )
        return FeeSuggestion(reason.value, min(fee, charged), rule)
    # The client cancelled: it depends on how close to pickup it is.
    hours = (pickup_time(booking) - now).total_seconds() / 3600
    if hours >= rules.free_hours:
        return FeeSuggestion(
            reason.value,
            ZERO,
            f"Cancelled {_hours_text(hours)} before pickup. Free until {rules.free_hours} hours before.",
        )
    fee = (daily_rate(booking) * rules.late_fee_days).quantize(CENT, rounding=ROUND_HALF_UP)
    fee = min(fee, charged)
    days = rules.late_fee_days
    days_text = "1 day's" if days == 1 else f"{days.normalize():f} days'"
    when = "after pickup time" if hours < 0 else f"{_hours_text(hours)} before pickup"
    return FeeSuggestion(
        reason.value,
        fee,
        f"Cancelled {when}, inside the {rules.free_hours}-hour window: {days_text} rental ({_money(currency, fee)}).",
    )


@dataclass
class CancelPreview:
    currency: str
    charged: Decimal
    kept: Decimal
    kept_no_refund: Decimal
    pickup_at: datetime
    hours_before_pickup: float
    rules: CancelRules
    options: list[FeeSuggestion]
    contract_signed: bool
    has_contract: bool
    open_invoices: int
    # The pots (the deposit is voided on cancel, so what came in on it goes back).
    booking_received: Decimal = Decimal(0)
    deposit_received: Decimal = Decimal(0)
    settled_back: Decimal = Decimal(0)


async def preview(db: AsyncSession, booking: Booking, now: Optional[datetime] = None) -> CancelPreview:
    now = now or datetime.now(timezone.utc)
    money = await booking_money(db, booking)
    rules = await rules_for(db, booking.tenant_id)
    contract = (
        await db.execute(
            select(Contract).where(Contract.booking_id == booking.id, Contract.tenant_id == booking.tenant_id)
        )
    ).scalars().first()
    open_invoices = len(
        (
            await db.execute(
                select(Invoice.id).where(
                    Invoice.booking_id == booking.id,
                    Invoice.tenant_id == booking.tenant_id,
                    Invoice.status != InvoiceStatus.void,
                )
            )
        ).all()
    )
    reasons = [CancellationReason.client_cancelled, CancellationReason.no_show, CancellationReason.agency_cancelled]
    return CancelPreview(
        currency=money.currency,
        charged=money.rent,
        kept=money.kept,
        kept_no_refund=money.kept_no_refund,
        pickup_at=pickup_time(booking),
        hours_before_pickup=(pickup_time(booking) - now).total_seconds() / 3600,
        rules=rules,
        options=[suggest_fee(booking, r, rules, money.rent, now) for r in reasons],
        contract_signed=bool(contract and (contract.status == ContractStatus.signed or contract.signed_by_client)),
        has_contract=bool(contract),
        open_invoices=open_invoices,
        booking_received=money.booking_received,
        deposit_received=money.deposit_received,
        settled_back=money.refunded + money.kept_no_refund,
    )


def _status_for(invoice: Invoice) -> InvoiceStatus:
    paid = Decimal(invoice.amount_paid or 0)
    due = Decimal(invoice.amount_due or 0)
    if paid >= due:
        return InvoiceStatus.paid
    if paid > 0:
        return InvoiceStatus.partially_paid
    return InvoiceStatus.sent


@dataclass
class Settlement:
    fee: Decimal
    voided_invoices: list[str] = field(default_factory=list)
    fee_invoice: Optional[str] = None
    contract: Optional[str] = None  # "voided" | "kept"


async def settle(db: AsyncSession, booking: Booking, fee: Decimal) -> Settlement:
    """Make the booking's charge equal the cancellation fee. Flush only; the caller commits."""
    fee = Decimal(fee).quantize(CENT, rounding=ROUND_HALF_UP)
    result = Settlement(fee=fee)
    docs = (
        await db.execute(
            select(Invoice)
            .where(
                Invoice.booking_id == booking.id,
                Invoice.tenant_id == booking.tenant_id,
                Invoice.status != InvoiceStatus.void,
            )
            .order_by(Invoice.id)
            .with_for_update()
        )
    ).scalars().all()
    real = [d for d in docs if d.doc_type == "invoice"]

    # The deposit never carries the fee: it's voided, and what was paid on it is owed back
    # (the agency still chooses how much goes back).
    rent = [d for d in real if d.invoice_kind not in ("deposit", "extras")]

    keeper: Optional[Invoice] = None
    if fee > 0:
        if rent:
            # The invoice holding the most money carries the fee (oldest on a tie).
            keeper = max(rent, key=lambda inv: (Decimal(inv.amount_paid or 0), -inv.id))
        else:
            keeper = Invoice(
                tenant_id=booking.tenant_id,
                booking_id=booking.id,
                invoice_number=await generate_invoice_number(db, booking.tenant_id),
                status=InvoiceStatus.sent,
                doc_type="invoice",
                invoice_kind="cancellation",
                amount_due=fee,
                amount_paid=ZERO,
                currency_code=booking.currency_code or "KES",
                due_date=datetime.now(timezone.utc),
                notes="Cancellation fee",
            )
            db.add(keeper)
            await db.flush()
        keeper.amount_due = fee
        keeper.discount_amount = ZERO
        keeper.discount_percent = ZERO
        keeper.discount_reason = None
        keeper.invoice_kind = "cancellation"
        keeper.notes = "Cancellation fee"
        keeper.status = _status_for(keeper)
        if keeper.status == InvoiceStatus.paid and not keeper.paid_at:
            keeper.paid_at = datetime.now(timezone.utc)
        result.fee_invoice = keeper.invoice_number

    for doc in docs:
        if doc is keeper:
            continue
        doc.status = InvoiceStatus.void
        result.voided_invoices.append(doc.invoice_number)

    contract = (
        await db.execute(
            select(Contract)
            .where(Contract.booking_id == booking.id, Contract.tenant_id == booking.tenant_id)
            .with_for_update()
        )
    ).scalars().first()
    if contract:
        if contract.status == ContractStatus.signed or contract.signed_by_client:
            result.contract = "kept"
        elif contract.status != ContractStatus.void:
            contract.status = ContractStatus.void
            contract.share_token = None
            result.contract = "voided"
    await db.flush()
    return result
