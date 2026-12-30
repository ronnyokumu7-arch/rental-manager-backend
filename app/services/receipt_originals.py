"""Sealed receipts: the same code on every print, the first print kept, and the
public check page's answers (user decision 2026-12-30: every agency, not a plan).

Two kinds of receipt:
  - "payment": one received payment (INV-…-P1, P2…), from the payment's own facts;
  - "paid": the invoice once it is fully paid, printed as a receipt, from the bill's
    facts (total, what was paid, every payment).

The seal code is a keyed fingerprint (HMAC-SHA256 from SECRET_KEY) of those facts,
so every print of the same receipt carries the same code and a made-up one matches
nothing. The first print is kept as the original (private storage, SHA-256), in the
same request that printed it: no copy is ever handed out without its original kept.

The receipts' QR opens the check page (rentalgarage.co.ke/check/<invoices.check_token>):
every kept receipt of the invoice with its status, money paid back on the booking,
and a seal-code box that confirms a printed copy and opens the original.

Statuses: a payment receipt is valid while its payment stands, cancelled once the
payment or the invoice is voided. A paid receipt is valid while the bill still
reads as it did (same facts, same code); replaced once the bill changed after it was
paid; cancelled once the invoice is voided. Receipts never change: only their
status does.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
from decimal import Decimal
from typing import Any, Optional

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.models.invoices import Invoice, InvoiceStatus
from app.models.payments import Payment, PaymentStatus
from app.models.receipt_originals import ReceiptOriginal
from app.services.document_art import SEAL_ALPHABET

logger = logging.getLogger(__name__)

_PURPOSE = b"rental-garage:receipt-seal:v1"
# Kept with the contract originals: the agency's private documents folder.
CATEGORY = "contract"

PAYMENT = "payment"
PAID = "paid"

VALID = "valid"
REPLACED = "replaced"
CANCELLED = "cancelled"


# ------------------------------------------------------------------ the code
def _key() -> bytes:
    return hmac.new(get_settings().SECRET_KEY.encode(), _PURPOSE, hashlib.sha256).digest()


def _money(value: Any) -> str:
    return format(Decimal(str(value or 0)).quantize(Decimal("0.01")), "f")


def _when(value) -> Optional[str]:
    return value.isoformat() if value else None


def _code(facts: dict) -> str:
    data = json.dumps(facts, sort_keys=True, default=str, separators=(",", ":")).encode()
    number = int.from_bytes(hmac.new(_key(), data, hashlib.sha256).digest(), "big")
    chars = []
    for _ in range(12):
        number, i = divmod(number, len(SEAL_ALPHABET))
        chars.append(SEAL_ALPHABET[i])
    c = "".join(chars)
    return f"{c[:4]}-{c[4:8]}-{c[8:]}"


def _method(payment: Payment) -> str:
    return getattr(payment.method, "value", payment.method) or ""


def payment_code(invoice: Invoice, payment: Payment) -> Optional[str]:
    """The seal of one received payment's receipt; None if there is no receipt."""
    if payment.status != PaymentStatus.completed or invoice.status == InvoiceStatus.void:
        return None
    return _code({
        "kind": PAYMENT,
        "tenant": invoice.tenant_id,
        "invoice": invoice.id,
        "number": invoice.invoice_number,
        "payment": payment.id,
        "amount": _money(payment.amount),
        "currency": payment.currency_code or invoice.currency_code or "KES",
        "method": _method(payment),
        "reference": payment.reference or "",
        "paid_at": _when(payment.paid_at or payment.created_at),
    })


def paid_code(invoice: Invoice, payments: list[Payment]) -> Optional[str]:
    """The seal of the paid invoice printed as a receipt; None unless it is paid."""
    from app.services.invoice_pdf import money_state

    if money_state(invoice) != "paid":
        return None
    return _code({
        "kind": PAID,
        "tenant": invoice.tenant_id,
        "invoice": invoice.id,
        "number": invoice.invoice_number,
        "total": _money(invoice.amount_due),
        "paid": _money(invoice.amount_paid),
        "currency": invoice.currency_code or "KES",
        "payments": [[p.id, _money(p.amount)] for p in payments],
    })


# ------------------------------------------------------------- the originals
async def stored(db: AsyncSession, invoice_id: int, seal_code: Optional[str]) -> Optional[ReceiptOriginal]:
    if not seal_code:
        return None
    return (
        await db.execute(
            select(ReceiptOriginal).where(
                ReceiptOriginal.invoice_id == invoice_id, ReceiptOriginal.seal_code == seal_code
            )
        )
    ).scalars().first()


async def remember(db: AsyncSession, *, invoice: Invoice, payment: Optional[Payment], receipt_no: str,
                   seal_code: str, amount: Any, issued_at, pdf: bytes) -> None:
    """Keep this first print as the original. Saved with the request (get_db commits
    it); if two prints race, the first one stays."""
    from app.services.contract_originals import _store

    if await stored(db, invoice.id, seal_code):
        return
    url = await _store(invoice.tenant_id, pdf)
    await db.execute(
        insert(ReceiptOriginal)
        .values(
            tenant_id=invoice.tenant_id, invoice_id=invoice.id, payment_id=payment.id if payment else None,
            kind=PAYMENT if payment else PAID, receipt_no=receipt_no[:40], seal_code=seal_code,
            amount=Decimal(str(amount or 0)), currency_code=(invoice.currency_code or "KES")[:3],
            issued_at=issued_at, sha256=hashlib.sha256(pdf).hexdigest(), file_url=url, size_bytes=len(pdf),
        )
        .on_conflict_do_nothing(constraint="uq_receipt_originals_invoice_seal")
    )


async def fetch(original: ReceiptOriginal) -> Optional[bytes]:
    """The original's bytes, only if they still match the saved fingerprint."""
    from app.services.contract_originals import fetch as fetch_document

    return await fetch_document(original)


# ------------------------------------------------------------ what is valid
async def _payments(db: AsyncSession, invoice: Invoice) -> list[Payment]:
    return list(
        (await db.execute(select(Payment).where(Payment.invoice_id == invoice.id))).scalars().all()
    )


async def receipts(db: AsyncSession, invoice: Invoice) -> list[dict]:
    """Every kept receipt of this invoice, newest first, with its status now."""
    from app.services.invoice_pdf import _completed_payments

    kept = (
        await db.execute(
            select(ReceiptOriginal).where(ReceiptOriginal.invoice_id == invoice.id)
            .order_by(ReceiptOriginal.issued_at.desc().nullslast(), ReceiptOriginal.id.desc())
        )
    ).scalars().all()
    payments = {p.id: p for p in await _payments(db, invoice)}
    paid_now = paid_code(invoice, await _completed_payments(db, invoice))
    rows = []
    for o in kept:
        if invoice.status == InvoiceStatus.void:
            status = CANCELLED
        elif o.kind == PAYMENT:
            p = payments.get(o.payment_id)
            status = VALID if p is not None and p.status == PaymentStatus.completed else CANCELLED
        else:
            status = VALID if o.seal_code == paid_now else REPLACED
        rows.append({"original": o, "status": status})
    return rows


async def match(db: AsyncSession, invoice: Invoice, typed: str) -> Optional[ReceiptOriginal]:
    """The kept receipt whose seal code was typed, or None."""
    from app.services.contract_originals import normal_code

    return await stored(db, invoice.id, normal_code(typed) or None)
