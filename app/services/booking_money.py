"""One money story per booking: what the client is charged, what they paid,
what went back to them, and what is still owed either way.

    charged   = the booking's invoices (not quotations, not void ones). A cancelled
                booking with none charges 0 (it was cancelled free). Otherwise a booking
                that never had an invoice uses its total price.
    received  = what the booking's invoices show as paid, void invoices included:
                money that arrived is real even if its invoice was voided. (The
                invoice's paid amount moves with every confirmed or voided payment,
                and it's what every other screen shows, so the two always agree.)
    refunded  = refunds paid back (not void ones).
    kept      = received − refunded   (money the agency holds)
    kept_no_refund = overpaid money the agency DECIDED to keep (refund rows of
                kind "kept", not void). No money moves; it stops being owed back.
    balance   = charged + kept_no_refund − kept
                (above 0: client owes; below 0: agency owes back)

Deposits and extra charges (phase 7) are invoices too (invoice_kind "deposit" /
"extras"), so they're inside charged and received. But the deposit is its own
pot (user decision 2026-12-24): money overpaid on the booking never pays an
unpaid deposit. One way only: deposit money that came in does cover what the
client still owes on the booking (a no-show fee, extra charges), as a deposit should.

    booking pot = every invoice except the deposit (rent, extra days, extra
                  charges, cancellation fee)
    deposit pot = the deposit invoice (what it asks, what came in on it)
    refund_owed = what the pots owe back, less what was refunded or kept
    client_owes = what the pots are still owed (+ any refund beyond what was owed)

With no deposit this is the same as the single balance above. `rent` is the charge without
them: what the booking itself costs (cancellation fees are worked out from it).
Before check-in the deposit invoice asks for the whole deposit; at check-in it
drops to what covers the charges, and the rest shows as owed back.

Overpaid money is never kept as credit for later bookings (user decision
2026-12-23), and refunds are never enforced: the agency decides how much of an
overpayment to give back (user decision 2026-12-23). Nothing here is stored
except those decisions, so it can't drift.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Optional

from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.companies.models import Company
from app.models.bookings import Booking, BookingStatus
from app.models.clients import Client
from app.models.invoices import Invoice, InvoiceStatus
from app.models.refunds import Refund, RefundKind, RefundStatus

ZERO = Decimal("0")
# invoice_kind values for the money held or billed at close-out.
DEPOSIT = "deposit"
EXTRAS = "extras"


@dataclass
class BookingMoney:
    currency: str
    charged: Decimal
    received: Decimal
    refunded: Decimal
    kept: Decimal
    kept_no_refund: Decimal
    balance: Decimal
    refund_owed: Decimal
    client_owes: Decimal
    # What the booking itself costs (no deposit, no extra charges).
    rent: Decimal = ZERO
    # Deposit asked (live deposit invoice, or the booking's deposit before one exists) and paid.
    deposit_asked: Decimal = ZERO
    deposit_paid: Decimal = ZERO
    # Extra charges billed on top of what the deposit covered.
    extras: Decimal = ZERO
    # The two pots (see the top of this file). Deposit received counts void
    # deposit invoices too: money that came in is real.
    booking_charged: Decimal = ZERO
    booking_received: Decimal = ZERO
    deposit_received: Decimal = ZERO
    # Discounts given on the booking's live invoices (not the deposit), for showing.
    discount: Decimal = ZERO
    # The booking's own price, and what an agreed total added to it (above 0) or took
    # off without a recorded discount (below 0, older invoices). For showing:
    # original_price + price_change - discount = rent. No price change once cancelled.
    original_price: Decimal = ZERO
    price_change: Decimal = ZERO

    def after(self, *, booking_charged: Optional[Decimal] = None, deposit_due: Optional[Decimal] = None) -> tuple[Decimal, Decimal]:
        """(refund_owed, client_owes) if the pots were charged this instead. For previews."""
        return owed_both_ways(
            self.booking_charged if booking_charged is None else Decimal(booking_charged),
            self.booking_received,
            self.deposit_asked if deposit_due is None else Decimal(deposit_due),
            self.deposit_received,
            self.refunded + self.kept_no_refund,
        )


def owed_both_ways(
    booking_charged: Decimal, booking_received: Decimal, deposit_due: Decimal, deposit_received: Decimal,
    settled_back: Decimal,
) -> tuple[Decimal, Decimal]:
    """(refund_owed, client_owes). settled_back = refunded + kept by decision.

    One way only: a deposit that came in covers what the client still owes on the
    booking (that's what a deposit is for), but money overpaid on the booking never
    pays an unpaid deposit."""
    b = booking_charged - booking_received          # above 0: owed on the booking
    d = deposit_due - deposit_received              # below 0: deposit money held beyond what it covers
    owed_back = max(ZERO, -b) + max(ZERO, -d - max(ZERO, b))
    still_owed = max(ZERO, b - max(ZERO, -d)) + max(ZERO, d)
    return max(ZERO, owed_back - settled_back), still_owed + max(ZERO, settled_back - owed_back)


def _settle(
    currency: str, charged: Decimal, received: Decimal, refunded: Decimal, kept_no_refund: Decimal = ZERO
) -> BookingMoney:
    kept = received - refunded
    balance = charged + kept_no_refund - kept
    return BookingMoney(
        currency=currency,
        charged=charged,
        received=received,
        refunded=refunded,
        kept=kept,
        kept_no_refund=kept_no_refund,
        balance=balance,
        refund_owed=max(ZERO, -balance),
        client_owes=max(ZERO, balance),
    )


async def booking_money(db: AsyncSession, booking: Booking) -> BookingMoney:
    tenant_id = booking.tenant_id
    invoices = (
        await db.execute(
            select(
                Invoice.id, Invoice.amount_due, Invoice.amount_paid, Invoice.status, Invoice.doc_type,
                Invoice.invoice_kind, Invoice.discount_amount,
            ).where(Invoice.booking_id == booking.id, Invoice.tenant_id == tenant_id)
        )
    ).all()
    rows = (
        await db.execute(
            select(Refund.kind, func.coalesce(func.sum(Refund.amount), 0))
            .where(
                Refund.booking_id == booking.id,
                Refund.tenant_id == tenant_id,
                Refund.status == RefundStatus.completed,
            )
            .group_by(Refund.kind)
        )
    ).all()
    return _money(booking, invoices, {getattr(k, "value", k): Decimal(v) for k, v in rows})


async def money_for_bookings(db: AsyncSession, bookings: list) -> dict[int, BookingMoney]:
    """booking_money() for a whole list in two queries: what the lists show, so a
    discount, a deposit or a refund reads the same there as on the booking page.
    Each booking needs id, tenant_id, status, total_amount, deposit_amount, currency_code."""
    if not bookings:
        return {}
    ids = [b.id for b in bookings]
    tenants = {b.id: b.tenant_id for b in bookings}
    invoices = (
        await db.execute(
            select(
                Invoice.booking_id, Invoice.tenant_id, Invoice.id, Invoice.amount_due, Invoice.amount_paid,
                Invoice.status, Invoice.doc_type, Invoice.invoice_kind, Invoice.discount_amount,
            ).where(Invoice.booking_id.in_(ids))
        )
    ).all()
    refunds = (
        await db.execute(
            select(Refund.booking_id, Refund.tenant_id, Refund.kind, func.coalesce(func.sum(Refund.amount), 0))
            .where(Refund.booking_id.in_(ids), Refund.status == RefundStatus.completed)
            .group_by(Refund.booking_id, Refund.tenant_id, Refund.kind)
        )
    ).all()
    by_booking: dict[int, list] = {i: [] for i in ids}
    for inv in invoices:
        if inv.tenant_id == tenants.get(inv.booking_id):  # the booking's own agency only
            by_booking[inv.booking_id].append(inv)
    kinds: dict[int, dict] = {i: {} for i in ids}
    for booking_id, tenant_id, kind, amount in refunds:
        if tenant_id == tenants.get(booking_id):
            kinds[booking_id][getattr(kind, "value", kind)] = Decimal(amount)
    return {b.id: _money(b, by_booking[b.id], kinds[b.id]) for b in bookings}


def payment_state(m: BookingMoney) -> str:
    """One word for a list: refund_owed, unpaid, partly_paid, paid or nothing_due."""
    if m.refund_owed > 0:
        return "refund_owed"
    if m.client_owes > 0:
        return "partly_paid" if m.kept > 0 else "unpaid"
    return "paid" if m.kept > 0 or m.kept_no_refund > 0 else "nothing_due"


def _money(booking, invoices: list, by_kind: dict) -> BookingMoney:
    """The sums at the top of this file, from the booking's invoice rows and its
    completed refunds by kind."""
    real = [inv for inv in invoices if inv.doc_type == "invoice"]
    live = [inv for inv in real if inv.status != InvoiceStatus.void]

    def due(kind: str) -> Decimal:
        return sum((inv.amount_due or ZERO for inv in live if inv.invoice_kind == kind), ZERO)

    deposit_paid = sum(
        (inv.amount_paid or ZERO for inv in real if inv.invoice_kind == DEPOSIT and inv.status != InvoiceStatus.void),
        ZERO,
    )
    extras = due(EXTRAS)
    if real or booking.status == BookingStatus.cancelled:
        # A cancelled booking owes only its live invoices: the cancellation fee,
        # or nothing when it was cancelled free (its price no longer applies).
        charged = sum((inv.amount_due or ZERO for inv in live), ZERO)
        deposit_asked = due(DEPOSIT)   # the deposit invoice is made with the booking invoice
        rent = charged - deposit_asked - extras
    else:
        rent = Decimal(booking.total_amount or 0)
        deposit_asked = Decimal(booking.deposit_amount or 0)
        charged = rent + deposit_asked

    received = sum((inv.amount_paid or ZERO for inv in invoices), ZERO)
    out = _settle(
        booking.currency_code or "KES",
        Decimal(charged),
        Decimal(received),
        by_kind.get(RefundKind.paid.value, ZERO),
        by_kind.get(RefundKind.kept.value, ZERO),
    )
    out.rent = Decimal(rent)
    out.deposit_asked = Decimal(deposit_asked)
    out.deposit_paid = Decimal(deposit_paid)
    out.extras = Decimal(extras)
    out.deposit_received = sum(
        (inv.amount_paid or ZERO for inv in real if inv.invoice_kind == DEPOSIT), ZERO
    )
    out.booking_charged = Decimal(charged) - out.deposit_asked
    out.booking_received = Decimal(received) - out.deposit_received
    out.discount = sum(
        (Decimal(getattr(inv, "discount_amount", None) or 0) for inv in live if inv.invoice_kind != DEPOSIT), ZERO
    )
    out.original_price = Decimal(booking.total_amount or 0)
    if real and booking.status != BookingStatus.cancelled:
        rent_discount = sum(
            (Decimal(getattr(inv, "discount_amount", None) or 0) for inv in live if inv.invoice_kind not in (DEPOSIT, EXTRAS)),
            ZERO,
        )
        out.price_change = out.rent + rent_discount - out.original_price
    out.refund_owed, out.client_owes = out.after()
    out.balance = out.client_owes - out.refund_owed
    return out


@dataclass
class OwedRefund:
    booking_id: int
    booking_number: Optional[str]
    client_id: Optional[int]
    client_name: Optional[str]
    currency: str
    amount: Decimal
    company_id: Optional[int] = None  # the company that paid: client_name is its name


async def refunds_owed(db: AsyncSession, tenant_id: int) -> list[OwedRefund]:
    """Every booking of this agency where money is owed back to the client, largest first.
    The same sum as booking_money(), done in the database: each pot on its own."""
    is_dep = (Invoice.invoice_kind == DEPOSIT) & (Invoice.doc_type == "invoice")
    live_real = (Invoice.doc_type == "invoice") & (Invoice.status != InvoiceStatus.void)
    inv = (
        select(
            Invoice.booking_id.label("booking_id"),
            func.sum(case((is_dep, 0), else_=Invoice.amount_paid)).label("b_received"),
            func.sum(case((is_dep, Invoice.amount_paid), else_=0)).label("d_received"),
            func.sum(case((live_real & ~is_dep, Invoice.amount_due), else_=0)).label("b_charged"),
            func.sum(case((live_real & is_dep, Invoice.amount_due), else_=0)).label("d_due"),
            # One real invoice (void ones too) means the invoices are the charge.
            func.count(case((Invoice.doc_type == "invoice", 1))).label("real"),
        )
        .where(Invoice.tenant_id == tenant_id, Invoice.booking_id.is_not(None))
        .group_by(Invoice.booking_id)
        .subquery()
    )
    # Paid back and kept-by-decision both settle what was overpaid.
    refunded = (
        select(Refund.booking_id.label("booking_id"), func.sum(Refund.amount).label("amount"))
        .where(Refund.tenant_id == tenant_id, Refund.status == RefundStatus.completed)
        .group_by(Refund.booking_id)
        .subquery()
    )
    no_real = (inv.c.real == 0) & (Booking.status != BookingStatus.cancelled)
    b_charged = case((no_real, func.coalesce(Booking.total_amount, 0)), else_=inv.c.b_charged)
    d_due = case((no_real, func.coalesce(Booking.deposit_amount, 0)), else_=inv.c.d_due)
    # owed_both_ways() in SQL: the deposit covers what's owed on the booking, never the other way.
    b = b_charged - inv.c.b_received
    d = d_due - inv.c.d_received
    owed = (
        func.greatest(0, -b)
        + func.greatest(0, -d - func.greatest(0, b))
        - func.coalesce(refunded.c.amount, 0)
    )
    rows = (
        await db.execute(
            select(Booking.id, Booking.booking_number, Booking.currency_code, Client.id, Client.full_name,
                   Company.id, Company.name, owed)
            .select_from(inv)
            .join(Booking, Booking.id == inv.c.booking_id)
            .outerjoin(refunded, refunded.c.booking_id == inv.c.booking_id)
            .outerjoin(Client, (Client.id == Booking.client_id) & (Client.tenant_id == tenant_id))
            .outerjoin(Company, (Company.id == Booking.company_id) & (Company.tenant_id == tenant_id))
            .where(Booking.tenant_id == tenant_id, owed > 0)
            .order_by(owed.desc(), Booking.id.desc())
        )
    ).all()
    return [
        OwedRefund(
            booking_id=bid,
            booking_number=number,
            client_id=None if company_id else cid,
            client_name=company_name or cname,
            company_id=company_id,
            currency=currency or "KES",
            amount=Decimal(amount),
        )
        for bid, number, currency, cid, cname, company_id, company_name, amount in rows
    ]
