"""The public check page, one address for every sealed document:
rentalgarage.co.ke/check/<token>, the QR on signed agreements and on receipts.
No sign-in.

GET  /check/{token}            what the token belongs to ("agreement" or "receipt") and its records
POST /check/{token}/verify     is this printed seal code genuine?
POST /check/{token}/original   the original PDF, for a genuine code

The token is a contract's or an invoice's check_token. Agreements answer exactly as
/contracts/public/check/* (kept for the pages already printed and the live site).

A receipt check shows the agency, the invoice and booking numbers, the payer's
initial and surname, the bill (total, paid, balance), every kept receipt with its
status (valid, replaced, cancelled), the payments received and money paid back on
the booking. Never transaction codes, phones, emails or IDs. The original PDF needs
the seal code printed on the paper. See app/services/receipt_originals.py.
"""
from __future__ import annotations

from decimal import Decimal
from typing import Optional, Union

from fastapi import APIRouter, Depends, Request, Response
from sqlalchemy import select

from app.core.errors import NotFoundError, ServerError
from app.core.limiter import limiter
from app.db.database import get_db, set_public_rls_context, set_rls_context
from app.companies.payer import is_company_trip, payer
from app.models.bookings import Booking
from app.models.clients import Client
from app.models.contracts import Contract
from app.models.invoices import Invoice
from app.models.refunds import Refund, RefundKind, RefundStatus
from app.models.tenants import Tenant
from app.routers.contract.check import (
    SealCode,
    _iso,
    _short_name,
    agreement_data,
    agreement_original,
    agreement_verify,
)
from app.schemas.standard_response import success_with_data
from app.services import receipt_originals
from app.services.invoice_pdf import METHOD_LABEL, _completed_payments, money_state

router = APIRouter(prefix="/check", tags=["check"])

AGREEMENT = "agreement"
RECEIPT = "receipt"


def _not_found() -> NotFoundError:
    return NotFoundError(
        title="Record Not Found",
        message="We couldn't find this record. Check that the link or QR code is complete.",
    )


async def _resolve(db, token: str) -> Union[Contract, Invoice]:
    if not token or len(token) > 64:
        raise _not_found()
    await set_public_rls_context(db, token)
    found = (await db.execute(select(Contract).where(Contract.check_token == token))).scalars().first()
    if found is None:
        found = (await db.execute(select(Invoice).where(Invoice.check_token == token))).scalars().first()
    if found is None:
        raise _not_found()
    await set_rls_context(db, tenant_id=found.tenant_id)
    return found


def _amount(value) -> str:
    return format(Decimal(str(value or 0)).quantize(Decimal("0.01")), "f")


def _method(value) -> str:
    return METHOD_LABEL.get(getattr(value, "value", value), "Payment")


async def receipt_data(db, invoice: Invoice) -> dict:
    booking = await db.get(Booking, invoice.booking_id) if invoice.booking_id else None
    client = await db.get(Client, booking.client_id) if booking is not None and booking.client_id else None
    tenant = await db.get(Tenant, invoice.tenant_id)
    payments = await _completed_payments(db, invoice)
    refunds = []
    if booking is not None:
        refunds = (
            await db.execute(
                select(Refund).where(
                    Refund.booking_id == booking.id,
                    Refund.kind == RefundKind.paid,
                    Refund.status == RefundStatus.completed,
                ).order_by(Refund.paid_at)
            )
        ).scalars().all()
    total, paid = Decimal(str(invoice.amount_due or 0)), Decimal(str(invoice.amount_paid or 0))
    return {
        "agency": (getattr(tenant, "name", None) or "").upper() or None,
        "invoice_number": invoice.invoice_number,
        "booking_number": getattr(booking, "booking_number", None),
        # A company is named in full; a person by initial and surname.
        "payer": payer(booking, None).name if is_company_trip(booking) else _short_name(getattr(client, "full_name", None)),
        "currency": invoice.currency_code or "KES",
        "state": money_state(invoice),
        "total": _amount(total),
        "paid": _amount(paid),
        "balance": _amount(max(Decimal(0), total - paid)),
        "receipts": [
            {
                "receipt_no": r["original"].receipt_no,
                "kind": r["original"].kind,
                "amount": _amount(r["original"].amount),
                "issued_at": _iso(r["original"].issued_at),
                "status": r["status"],
            }
            for r in await receipt_originals.receipts(db, invoice)
        ],
        "payments": [
            {"amount": _amount(p.amount), "method": _method(p.method), "paid_at": _iso(p.paid_at or p.created_at)}
            for p in payments
        ],
        "refunds": [
            {"amount": _amount(r.amount), "method": _method(r.method) if r.method else None, "paid_at": _iso(r.paid_at)}
            for r in refunds
        ],
    }


async def _receipt_status(db, invoice: Invoice, kept_id: int) -> Optional[str]:
    rows = await receipt_originals.receipts(db, invoice)
    return next((r["status"] for r in rows if r["original"].id == kept_id), None)


@router.get("/{token}", response_model=dict)
@limiter.limit("30/minute")
async def check(request: Request, token: str, db=Depends(get_db)):
    found = await _resolve(db, token)
    if isinstance(found, Contract):
        return success_with_data(
            title="Agreement Found",
            message="Here is every version of this agreement and whether it is valid.",
            data={"kind": AGREEMENT, **await agreement_data(db, found)},
        )
    return success_with_data(
        title="Receipts Found",
        message="Here is every receipt of this invoice and whether it is valid.",
        data={"kind": RECEIPT, **await receipt_data(db, found)},
    )


@router.post("/{token}/verify", response_model=dict)
@limiter.limit("10/minute")
async def verify(request: Request, token: str, payload: SealCode, db=Depends(get_db)):
    found = await _resolve(db, token)
    if isinstance(found, Contract):
        return await agreement_verify(db, found, payload.seal_code)
    kept = await receipt_originals.match(db, found, payload.seal_code)
    if kept is None:
        return success_with_data(
            title="No Match",
            message="This seal code doesn't match any receipt of this invoice. The copy may not be genuine.",
            data={"matched": False},
        )
    return success_with_data(
        title="Genuine",
        message=f"This seal code belongs to receipt {kept.receipt_no}.",
        data={
            "matched": True,
            "receipt_no": kept.receipt_no,
            "kind": kept.kind,
            "amount": _amount(kept.amount),
            "currency": kept.currency_code,
            "issued_at": _iso(kept.issued_at),
            "status": await _receipt_status(db, found, kept.id),
            "seal_code": kept.seal_code,
        },
    )


@router.post("/{token}/original")
@limiter.limit("10/minute")
async def original(request: Request, token: str, payload: SealCode, db=Depends(get_db)):
    found = await _resolve(db, token)
    if isinstance(found, Contract):
        return await agreement_original(db, found, payload.seal_code)
    kept = await receipt_originals.match(db, found, payload.seal_code)
    if kept is None:
        raise NotFoundError(title="No Match", message="This seal code doesn't match any receipt of this invoice.")
    pdf = await receipt_originals.fetch(kept)
    if pdf is None:
        raise ServerError(
            title="Original Not Available",
            message="We couldn't open the original just now. Please try again in a moment.",
        )
    return Response(
        content=pdf, media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="receipt-{kept.receipt_no}-original.pdf"'},
    )
