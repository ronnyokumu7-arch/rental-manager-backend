# app/services/activity_logs/enrich.py
"""
Fill in missing details on payment, contract and booking activity when it is read.

Some entries were written without the client (a contract signed on the public
page, a payment recorded from an invoice) and older entries never had the
contract number or booking. Reading them back from the real records here
mends old and new entries alike, without touching the stored rows.

Only empty fields are filled: whatever was stored at the time wins.
"""
from typing import Iterable, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.companies.payer import is_company_trip, payer
from app.models.bookings import Booking
from app.models.contracts import Contract
from app.models.invoices import Invoice
from app.models.payments import Payment
from app.schemas.activity_log import ActivityLogOut

PAYMENT_ACTIONS = {"payment_received"}
CONTRACT_ACTIONS = {"contract_sent", "contract_signed"}
# Booking entries (target_type "booking"): created, status and date changes.
BOOKING_ACTIONS = {
    "create_booking",
    "update_booking_status",
    "extend_booking",
    "booking_extend",
    "booking_reduce",
    "booking_reschedule",
    "booking_ended_early",
}


def _fill(summary: dict, **values) -> None:
    for key, value in values.items():
        if value not in (None, "") and summary.get(key) in (None, ""):
            summary[key] = value


def _money(currency: Optional[str], amount) -> Optional[str]:
    if amount is None:
        return None
    return f"{currency or 'KES'} {amount:,.2f}"


async def enrich_activity(db: AsyncSession, logs: Iterable[ActivityLogOut]) -> None:
    """Fills summary fields in place for payment, contract and booking entries."""
    logs = list(logs)
    payment_ids = {l.target_id for l in logs if l.action in PAYMENT_ACTIONS and l.target_id}
    contract_ids = {l.target_id for l in logs if l.action in CONTRACT_ACTIONS and l.target_id}
    booking_ids = {
        l.target_id for l in logs if l.action in BOOKING_ACTIONS and l.target_type == "booking" and l.target_id
    }
    if not payment_ids and not contract_ids and not booking_ids:
        return

    payments = {}
    if payment_ids:
        rows = await db.execute(
            select(Payment)
            .options(selectinload(Payment.invoice).selectinload(Invoice.booking).selectinload(Booking.client))
            .where(Payment.id.in_(payment_ids))
        )
        payments = {p.id: p for p in rows.scalars().all()}

    contracts = {}
    if contract_ids:
        rows = await db.execute(
            select(Contract)
            .options(selectinload(Contract.booking).selectinload(Booking.client))
            .where(Contract.id.in_(contract_ids))
        )
        contracts = {c.id: c for c in rows.scalars().all()}

    bookings = {}
    if booking_ids:
        rows = await db.execute(
            select(Booking)
            .options(selectinload(Booking.client), selectinload(Booking.vehicle))
            .where(Booking.id.in_(booking_ids))
        )
        bookings = {b.id: b for b in rows.scalars().all()}

    for log in logs:
        summary = dict(log.summary or {})
        booking = None
        if log.action in BOOKING_ACTIONS:
            if log.target_type != "booking":
                continue
            booking = bookings.get(log.target_id)
            if not booking or booking.tenant_id != log.tenant_id:
                continue
            vehicle = booking.vehicle
            if vehicle is not None and vehicle.tenant_id == log.tenant_id:
                _fill(
                    summary,
                    vehicle=" ".join(p for p in (vehicle.make, vehicle.model) if p) or None,
                    plate_number=vehicle.plate_number,
                )
        elif log.action in PAYMENT_ACTIONS:
            payment = payments.get(log.target_id)
            # Same agency only: a stray id must never pull another agency's data.
            if not payment or payment.tenant_id != log.tenant_id:
                continue
            invoice = payment.invoice
            booking = invoice.booking if invoice else None
            _fill(
                summary,
                amount=_money(payment.currency_code, payment.amount),
                reference=payment.reference,
                method=payment.method.value if payment.method else None,
                invoice_number=invoice.invoice_number if invoice else None,
            )
        else:
            contract = contracts.get(log.target_id)
            if not contract or contract.tenant_id != log.tenant_id:
                continue
            booking = contract.booking
            _fill(summary, contract_number=contract.contract_number)

        if booking is not None and booking.tenant_id == log.tenant_id:
            # Payments name who pays; trips and contracts name who drives.
            who = payer(booking, booking.client) if log.action in PAYMENT_ACTIONS else booking.client
            name = getattr(who, "name", None) or getattr(who, "full_name", None)
            _fill(
                summary,
                booking_id=booking.id,
                booking_number=booking.booking_number,
                client_name=name,
                client_is_company=True if log.action in PAYMENT_ACTIONS and is_company_trip(booking) else None,
                client_phone=who.phone if who else None,
            )
        log.summary = summary
