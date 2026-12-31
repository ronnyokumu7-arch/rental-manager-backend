"""A discount that brings an invoice down to what was already paid makes it paid,
and the bookings lists read the same money as the booking page (user report
2026-12-30: a discounted booking paid in full still showed "Partly paid" at its old
price). Needs a THROWAWAY Postgres: see tests/_realdb.py.
"""
from decimal import Decimal as D
from types import SimpleNamespace

import pytest

from _realdb import requires_test_db
from test_contract_price import _discount, _load, db  # noqa: F401

from app.models.invoices import InvoiceStatus
from app.services.invoices import restatus_after_price_change


async def _invoice(db):
    from sqlalchemy import select

    from app.models.invoices import Invoice

    db.expire_all()
    return (await db.execute(select(Invoice).where(Invoice.booking_id == 1, Invoice.doc_type == "invoice",
                                             Invoice.invoice_kind != "deposit"))).scalars().first()


async def _part_paid(db, total="17000", paid="15000"):
    await _discount(db, total)
    invoice = await _invoice(db)
    invoice.amount_paid, invoice.status = D(paid), InvoiceStatus.partially_paid
    await db.commit()
    return invoice


async def _pay_deposit(db):
    from sqlalchemy import select

    from app.models.invoices import Invoice

    deposit = (await db.execute(select(Invoice).where(Invoice.booking_id == 1, Invoice.invoice_kind == "deposit"))).scalars().first()
    deposit.amount_paid, deposit.status = deposit.amount_due, InvoiceStatus.paid
    await db.commit()


async def _list_money(db):
    from app.routers.booking.management_read import _with_money
    from app.schemas.pagination import PaginatedResponse

    _c, booking = await _load(db)
    item = {"id": booking.id, "tenant_id": booking.tenant_id, "status": booking.status,
            "total_amount": booking.total_amount, "deposit_amount": booking.deposit_amount,
            "currency_code": booking.currency_code}
    page = await _with_money(db, PaginatedResponse(items=[item], total=1, page=1, page_size=50))
    return page.items[0]["money"]


@requires_test_db
@pytest.mark.asyncio
async def test_a_discount_down_to_what_was_paid_makes_the_invoice_paid(db):
    await _part_paid(db)
    await _discount(db, "15000", reason="Returning client")
    invoice = await _invoice(db)
    assert invoice.amount_due == D("15000") and invoice.status == InvoiceStatus.paid and invoice.paid_at


@requires_test_db
@pytest.mark.asyncio
async def test_a_smaller_discount_leaves_it_part_paid(db):
    await _part_paid(db)
    await _discount(db, "16000")
    assert (await _invoice(db)).status == InvoiceStatus.partially_paid


@requires_test_db
@pytest.mark.asyncio
async def test_the_list_shows_the_discounted_price_and_paid(db):
    from app.services.booking_money import booking_money

    await _part_paid(db)
    before = await _list_money(db)
    assert before["state"] == "partly_paid" and before["deposit"] == D("5000")
    await _discount(db, "15000")
    money = await _list_money(db)
    assert money["charged"] == D("15000")  # the booking's own price stays 17,000; the list shows what's charged
    assert money["client_owes"] == D("5000") and money["state"] == "partly_paid"  # only the deposit is left
    await _pay_deposit(db)
    money = await _list_money(db)
    assert money["state"] == "paid" and money["client_owes"] == 0
    _c, booking = await _load(db)
    page = await booking_money(db, booking)  # the booking page's sums
    assert (page.booking_charged, page.client_owes, page.refund_owed) == (money["charged"], money["client_owes"], money["refund_owed"])


@requires_test_db
@pytest.mark.asyncio
async def test_a_booking_with_no_invoice_shows_its_price_unpaid(db):
    money = await _list_money(db)
    assert money["charged"] == D("17000") and money["deposit"] == D("5000") and money["state"] == "unpaid"


def _inv(status, due, paid):
    return SimpleNamespace(status=status, amount_due=D(due), amount_paid=D(paid), paid_at=None)


def test_status_rules_after_a_price_change():
    cases = [
        (InvoiceStatus.partially_paid, "100", "100", InvoiceStatus.paid),
        (InvoiceStatus.sent, "100", "150", InvoiceStatus.paid),
        (InvoiceStatus.sent, "100", "40", InvoiceStatus.partially_paid),
        (InvoiceStatus.draft, "100", "0", InvoiceStatus.draft),        # nobody paid: stays a draft
        (InvoiceStatus.overdue, "100", "40", InvoiceStatus.overdue),   # still short and late
        (InvoiceStatus.overdue, "100", "100", InvoiceStatus.paid),
        (InvoiceStatus.void, "100", "100", InvoiceStatus.void),        # closed: never touched
    ]
    for status, due, paid, expected in cases:
        invoice = _inv(status, due, paid)
        restatus_after_price_change(invoice)
        assert invoice.status == expected, (status, due, paid)


@requires_test_db
@pytest.mark.asyncio
async def test_the_client_portal_shows_the_discounted_total(db):
    from sqlalchemy import select
    from sqlalchemy.orm import selectinload

    from app.models.bookings import Booking
    from app.routers.client_portal import _money, _to_portal_booking

    await _part_paid(db)
    await _discount(db, "15000", reason="Returning client")
    db.expire_all()
    booking = (await db.execute(select(Booking).options(selectinload(Booking.vehicle), selectinload(Booking.driver))
                                .where(Booking.id == 1))).scalars().first()
    out = _to_portal_booking(booking, (await _money(db, [booking])).get(booking.id))
    assert out.amount_charged == D("15000") and out.discount_amount == D("2000")
    assert out.total_amount == D("17000")  # the booking's own price is kept as it was


@requires_test_db
@pytest.mark.asyncio
async def test_the_list_route_fills_money_on_its_real_items(db):
    """Uncached pages hold BookingOut models, cached ones dicts: both get the money."""
    from sqlalchemy import select
    from sqlalchemy.orm import selectinload

    from app.models.bookings import Booking
    from app.routers.booking.management_read import _with_money, serialize_booking
    from app.schemas.pagination import paginate_items

    await _part_paid(db)
    await _discount(db, "15000")
    await _pay_deposit(db)
    db.expire_all()
    booking = (await db.execute(select(Booking).options(
        selectinload(Booking.client), selectinload(Booking.vehicle), selectinload(Booking.driver)
    ).where(Booking.id == 1))).scalars().first()
    item = serialize_booking(booking)
    page = await _with_money(db, paginate_items([item], total=1, page=1, page_size=50))
    money = page.items[0].money
    assert money.charged == D("15000") and money.state == "paid"
    cached = await _with_money(db, paginate_items([item.model_dump()], total=1, page=1, page_size=50))
    assert cached.items[0]["money"]["state"] == "paid"
