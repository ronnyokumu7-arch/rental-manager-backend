"""Quotations after they are sent (user decision 2027-01-01): a quotation never
becomes a booking by itself. The client accepting it tells the agency (a
notification and a Needs Attention item); staff then create the booking the
usual way and link it to the quotation (mark_quotation_booked), which takes it
off the Invoices page's Quotations panel. No particular car is promised: the
client sees the make and model "or similar", never the plate."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import BadRequestError, NotFoundError
from app.models.bookings import Booking
from app.models.clients import Client
from app.models.quotations import Quotation, QuotationStatus


async def mark_quotation_booked(db: AsyncSession, quotation: Quotation, booking_id: int) -> None:
    """Link the booking staff made for an accepted quotation. Doesn't commit."""
    booking = (await db.execute(select(Booking).where(
        Booking.id == booking_id, Booking.tenant_id == quotation.tenant_id,
    ))).scalars().first()
    if booking is None:
        raise NotFoundError(title="Booking Not Found", message="We couldn't find that booking. Refresh and try again.")
    if quotation.booking_id and quotation.booking_id != booking_id:
        raise BadRequestError(title="Quotation Already Booked", message="This quotation is already linked to another booking.")
    other = (await db.execute(select(Quotation.id).where(
        Quotation.booking_id == booking_id, Quotation.id != quotation.id,
    ))).scalars().first()
    if other is not None:
        raise BadRequestError(title="Booking Already Linked", message="That booking already belongs to another quotation.")
    quotation.booking_id = booking_id
    # The quote's page now leads the client to the booking's invoice and contract.
    quotation.share_token_expires_at = max(
        quotation.share_token_expires_at, datetime.now(timezone.utc) + timedelta(days=90)
    )
    if quotation.client_id is None:
        quotation.client_id = booking.client_id
    if quotation.status != QuotationStatus.accepted:
        quotation.status = QuotationStatus.accepted
        quotation.accepted_at = quotation.accepted_at or datetime.now(timezone.utc)
    await _charge_quoted_total(db, quotation, booking)


async def _charge_quoted_total(db: AsyncSession, quotation: Quotation, booking: Booking) -> None:
    """The booking keeps the price the client accepted (user decision 2027-01-01),
    even for a similar car: its invoice charges the quote's total. Lower than the
    booking's own price shows as a discount; higher is the plain price (the typed
    total rule, services/invoices.set_invoice_total). An invoice with money on it
    is left alone."""
    from app.models.invoices import Invoice, InvoiceStatus
    from app.services.invoices import set_invoice_total
    invoice = (await db.execute(select(Invoice).where(
        Invoice.booking_id == booking.id,
        Invoice.tenant_id == quotation.tenant_id,
        Invoice.doc_type == "invoice",
        Invoice.invoice_kind == "booking",
    ).order_by(Invoice.created_at.desc()))).scalars().first()
    if invoice is None or invoice.status not in (InvoiceStatus.draft, InvoiceStatus.sent):
        return
    if Decimal(invoice.amount_paid or 0) > 0:
        return
    set_invoice_total(invoice, booking, Decimal(quotation.amount_due), reason=f"Quotation {quotation.quotation_number}")


# ── Closing and clearing quotations (user decision 2027-01-01) ───────────────
# An unbooked quote expires when its link ends; once accepted, that is its pickup
# time (staff had until then to book it). It then shows "Expired · deletes
# in N days" on the Invoices page and is deleted 7 days later. Booked quotes stay:
# their booking points back to them.
KEEP_CLOSED = timedelta(days=7)
CLOSED_STATUSES = (QuotationStatus.expired, QuotationStatus.declined, QuotationStatus.cancelled)


async def expire_quotations(db: AsyncSession, now: datetime, tenant_id: int | None = None) -> int:
    """Expire unbooked quotes whose link has ended (accepting moves the end to the
    pickup time: routers/quotations.py). Doesn't commit."""
    from sqlalchemy import or_, update
    conditions = [
        or_(
            Quotation.status == QuotationStatus.sent,
            (Quotation.status == QuotationStatus.accepted) & Quotation.booking_id.is_(None),
        ),
        Quotation.share_token_expires_at <= now,
    ]
    if tenant_id is not None:
        conditions.append(Quotation.tenant_id == tenant_id)
    result = await db.execute(update(Quotation).where(*conditions).values(status=QuotationStatus.expired))
    return result.rowcount or 0


async def delete_quotation(db: AsyncSession, quotation: Quotation) -> None:
    """Delete an unbooked quote for good, with its client-details link. The person it
    put on the Clients list as Invited goes too, unless they were sent a newer link
    since. Doesn't commit."""
    from app.models.client_invite import ClientInvite
    from app.services.invited_clients import delete_invited_client, release_invite_files
    if quotation.booking_id:
        raise BadRequestError(
            title="Quotation Is Booked",
            message="This quotation became a booking. Cancel the booking instead.",
        )
    links = (await db.execute(select(ClientInvite).where(
        ClientInvite.token == quotation.share_token,
        ClientInvite.tenant_id == quotation.tenant_id,
    ))).scalars().all()
    for link in links:
        if link.client_id:
            person = (await db.execute(select(Client).where(
                Client.id == link.client_id,
                Client.tenant_id == quotation.tenant_id,
                Client.is_invited.is_(True),
            ))).scalars().first()
            if person is not None and (
                person.invite_expires_at is None
                or person.invite_expires_at <= quotation.share_token_expires_at
            ):
                await delete_invited_client(db, person)  # removes this link too
                continue
            if person is not None:
                continue  # sent a newer link: the person and this link stay with them
        await release_invite_files(db, link)
        await db.delete(link)
    await db.delete(quotation)


async def purge_closed_quotations(db: AsyncSession, now: datetime) -> int:
    """Delete unbooked closed quotes 7 days after their link ended. Doesn't commit."""
    stale = (await db.execute(select(Quotation).where(
        Quotation.status.in_(CLOSED_STATUSES),
        Quotation.booking_id.is_(None),
        Quotation.share_token_expires_at <= now - KEEP_CLOSED,
    ))).scalars().all()
    for quotation in stale:
        await delete_quotation(db, quotation)
    return len(stale)
