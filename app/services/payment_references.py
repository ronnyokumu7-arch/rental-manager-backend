"""One payment reference, one payment.

A client can report a payment from the public invoice (it waits as "pending")
and the agency can also record the same money by hand. Both used to count, so
the booking looked paid twice. Every path that adds money to an invoice now asks
here first: a reference already recorded, or already waiting to be confirmed,
anywhere in the agency, can't be used again.

References are compared without case or spaces ("qx1 ab2" == "QX1AB2"). Payments
with no reference (cash) are never blocked. Voided, rejected or failed payments
don't hold their reference.
"""
from decimal import Decimal
from typing import Optional

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ConflictError
from app.models.invoices import Invoice
from app.models.payments import Payment, PaymentStatus

HOLDS_REFERENCE = (PaymentStatus.pending, PaymentStatus.completed)


def normalize_reference(reference: Optional[str]) -> Optional[str]:
    if not reference:
        return None
    clean = "".join(reference.split()).upper()
    return clean or None


async def _lock(db: AsyncSession, tenant_id: int, ref: str) -> None:
    """Two people saving the same reference at the same moment wait for each other."""
    await db.execute(
        text("SELECT pg_advisory_xact_lock(hashtext(:key))"),
        {"key": f"payment-ref:{tenant_id}:{ref}"},
    )


async def find_payment_with_reference(
    db: AsyncSession, tenant_id: int, reference: Optional[str], *, exclude_payment_id: Optional[int] = None
) -> Optional[Payment]:
    """The live payment (pending or completed) already using this reference, if any."""
    ref = normalize_reference(reference)
    if ref is None:
        return None
    await _lock(db, tenant_id, ref)
    stmt = select(Payment).where(
        Payment.tenant_id == tenant_id,
        Payment.status.in_(HOLDS_REFERENCE),
        func.upper(func.regexp_replace(Payment.reference, r"\s", "", "g")) == ref,
    )
    if exclude_payment_id is not None:
        stmt = stmt.where(Payment.id != exclude_payment_id)
    return (await db.execute(stmt.order_by(Payment.id).limit(1))).scalars().first()


def _money(amount: Decimal, currency: str) -> str:
    value = Decimal(amount or 0)
    shown = f"{value:,.0f}" if value == value.to_integral_value() else f"{value:,.2f}"
    return f"{currency or 'KES'} {shown}"


async def _invoice_number(db: AsyncSession, payment: Payment) -> str:
    number = await db.scalar(select(Invoice.invoice_number).where(Invoice.id == payment.invoice_id))
    return number or f"invoice #{payment.invoice_id}"


async def assert_reference_free_for_agency(
    db: AsyncSession,
    tenant_id: int,
    reference: Optional[str],
    *,
    exclude_payment_id: Optional[int] = None,
    confirming: bool = False,
) -> None:
    """For staff: recording, confirming (confirming=True) or restoring a payment."""
    clash = await find_payment_with_reference(db, tenant_id, reference, exclude_payment_id=exclude_payment_id)
    if clash is None:
        return
    ref = normalize_reference(reference)
    money = _money(clash.amount, clash.currency_code)
    invoice = await _invoice_number(db, clash)
    if clash.status == PaymentStatus.pending:
        raise ConflictError(
            title="The client already reported this payment",
            message=(
                f"Ref {ref} ({money}) is waiting for you to confirm on {invoice}. "
                "Confirm that report instead of recording the payment again."
            ),
            field_errors={"reference": "Already reported by the client"},
        )
    raise ConflictError(
        title="This payment is already recorded",
        message=(
            f"Ref {ref} ({money}) is already counted on {invoice}. The same payment can't be counted twice."
            + (" Turn this report down as a duplicate." if confirming else "")
        ),
        field_errors={"reference": "Already recorded"},
    )


async def assert_reference_free_for_client(db: AsyncSession, tenant_id: int, reference: Optional[str]) -> None:
    """For the public invoice page: says no without showing another client's details."""
    clash = await find_payment_with_reference(db, tenant_id, reference)
    if clash is None:
        return
    raise ConflictError(
        title="This payment code was already used",
        message=(
            "A payment with this code is already recorded with the agency. "
            "If you made a new payment, enter the code from that payment's message."
        ),
        field_errors={"reference": "Already used"},
    )
