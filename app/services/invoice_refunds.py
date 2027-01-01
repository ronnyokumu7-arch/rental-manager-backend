"""Money paid back, shown on the invoice it came from (user decision 2027-01-01).

Refunds belong to a booking, not an invoice. For the client's documents each one is
placed on the invoice it paid back: deposit money (refunds.deposit_part) on the
deposit invoice, the rest on the booking's other invoices that were paid more than
they charge, oldest invoice first, each never beyond what it was overpaid. Refunds
go in the order they were made. Nothing is stored: it is worked out each time from
the same figures as app/services/booking_money.py.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.invoices import Invoice, InvoiceStatus
from app.models.refunds import Refund, RefundKind, RefundStatus

ZERO = Decimal(0)
DEPOSIT = "deposit"


@dataclass
class PaidBack:
    amount: Decimal
    paid_at: datetime
    method: Optional[str]
    reference: Optional[str]
    reason: Optional[str]


def place(invoices: list, refunds: list, invoice_id: int) -> list[PaidBack]:
    """The refunds (or parts of them) that paid back invoice `invoice_id`.

    invoices: the booking's live invoices (id, invoice_kind, amount_due, amount_paid).
    refunds: its completed money-paid-back rows, oldest first."""
    target = next((inv for inv in invoices if inv.id == invoice_id), None)
    if target is None:
        return []
    deposit_pot = (target.invoice_kind or "booking") == DEPOSIT
    same_pot = sorted(
        (inv for inv in invoices if ((inv.invoice_kind or "booking") == DEPOSIT) == deposit_pot), key=lambda inv: inv.id
    )
    room = {inv.id: max(ZERO, Decimal(inv.amount_paid or 0) - Decimal(inv.amount_due or 0)) for inv in same_pot}
    out: list[PaidBack] = []
    for r in refunds:
        part = Decimal(r.deposit_part or 0) if deposit_pot else Decimal(r.amount) - Decimal(r.deposit_part or 0)
        for inv in same_pot:
            if part <= 0:
                break
            take = min(part, room[inv.id])
            if take <= 0:
                continue
            room[inv.id] -= take
            part -= take
            if inv.id == invoice_id:
                out.append(
                    PaidBack(
                        amount=take,
                        paid_at=r.paid_at,
                        method=getattr(r.method, "value", r.method),
                        reference=r.reference,
                        reason=r.reason,
                    )
                )
    return out


async def paid_back_on_invoice(db: AsyncSession, invoice: Invoice) -> list[PaidBack]:
    """What went back to the client from this invoice, oldest first. Quotations and
    void invoices show none (a voided invoice's money is paid back from the booking)."""
    if not invoice.booking_id or invoice.doc_type != "invoice" or invoice.status == InvoiceStatus.void:
        return []
    invoices = (
        await db.execute(
            select(Invoice.id, Invoice.invoice_kind, Invoice.amount_due, Invoice.amount_paid).where(
                Invoice.booking_id == invoice.booking_id,
                Invoice.tenant_id == invoice.tenant_id,
                Invoice.doc_type == "invoice",
                Invoice.status != InvoiceStatus.void,
            )
        )
    ).all()
    refunds = (
        await db.execute(
            select(Refund)
            .where(
                Refund.booking_id == invoice.booking_id,
                Refund.tenant_id == invoice.tenant_id,
                Refund.kind == RefundKind.paid,
                Refund.status == RefundStatus.completed,
            )
            .order_by(Refund.paid_at, Refund.id)
        )
    ).scalars().all()
    if not refunds:
        return []
    return place(list(invoices), list(refunds), invoice.id)
