"""Chauffeur bookings priced per day (user decisions 2027-01-01 and 2027-01-02):
car rate per day + driver fee per day; a car rate typed lower than the rate on file
is a discount on every day (extra days included), typed higher is the price; the
driver fee is always the agreed fee; Edit booking can change both rates.

Needs a THROWAWAY Postgres: see tests/_realdb.py.
"""
from datetime import timedelta
from decimal import Decimal as D

import pytest
from sqlalchemy import select

from _realdb import requires_test_db
from test_trips_by_staff_realdb import STAFF, db, now  # noqa: F401

pytestmark = [pytest.mark.asyncio, requires_test_db]
DAY = timedelta(days=1)


async def _driver(db, did=1, *, fee="1500", own=False):
    from app.models.drivers import Driver, DriverEmploymentType

    db.add(Driver(id=did, tenant_id=1, full_name=f"Driver {did}", phone=f"+25471100000{did}", id_number=f"D{did}",
                  dl_number=f"DL{did}", daily_fee=D(fee), client_id=1 if own else None,
                  employment_type=DriverEmploymentType.client if own else DriverEmploymentType.in_house))
    await db.commit()


async def _book(db, days=3, *, details=None, driver=1, car=1):
    from app.models.bookings import Booking
    from app.schemas.booking import BookingCreate
    from app.services import booking_factory

    start = (now() + 3 * DAY).replace(minute=0, second=0, microsecond=0)
    made = await booking_factory.create_booking(db, BookingCreate(
        client_id=1, vehicle_id=car, pickup_at=start, scheduled_return_at=start + days * DAY,
        service_type="pro_driver", driver_id=driver, service_details=details), STAFF)
    bid = made.id if hasattr(made, "id") else made["id"]
    db.expire_all()
    return await db.get(Booking, bid)


async def _invoices(db, booking_id):
    from app.models.invoices import Invoice

    db.expire_all()
    return (await db.execute(select(Invoice).where(
        Invoice.booking_id == booking_id, Invoice.doc_type == "invoice",
        Invoice.invoice_kind.in_(("booking", "extension"))).order_by(Invoice.id))).scalars().all()


async def _charged(db, booking_id):
    return sum((D(i.amount_due) for i in await _invoices(db, booking_id)), D(0))


# ------------------------------------------------------------- new bookings
async def test_price_is_car_plus_driver_per_day(db):
    await _driver(db)
    b = await _book(db, 3)
    assert b.billable_days == 3
    assert D(b.total_amount) == 3 * 5000 + 3 * 1500
    assert D(b.daily_rate) == 5000
    assert b.service_details["car_rate"] == "5000" and b.service_details["driver_rate"] == "1500"
    assert b.service_details["car_rate_file"] == "5000"
    [inv] = await _invoices(db, b.id)
    assert D(inv.amount_due) == 19500 and D(inv.discount_amount or 0) == 0


async def test_a_lower_car_rate_is_a_discount(db):
    await _driver(db)
    b = await _book(db, 3, details={"car_rate": 4000})
    assert D(b.total_amount) == 19500                     # the booking keeps the rate on file
    [inv] = await _invoices(db, b.id)
    assert D(inv.amount_due) == 3 * 4000 + 3 * 1500
    assert D(inv.discount_amount) == 3000
    assert "4,000 a day" in inv.discount_reason


async def test_a_higher_car_rate_is_the_price(db):
    await _driver(db)
    b = await _book(db, 2, details={"car_rate": 6000})
    assert D(b.total_amount) == 2 * 6000 + 2 * 1500
    assert D(b.daily_rate) == 6000
    [inv] = await _invoices(db, b.id)
    assert D(inv.amount_due) == 15000 and D(inv.discount_amount or 0) == 0


async def test_the_driver_fee_is_the_agreed_fee(db):
    await _driver(db)
    b = await _book(db, 2, details={"driver_rate": 1000})
    assert D(b.total_amount) == 2 * 5000 + 2 * 1000
    [inv] = await _invoices(db, b.id)
    assert D(inv.discount_amount or 0) == 0               # never a discount


async def test_the_clients_own_driver_costs_nothing(db):
    await _driver(db, own=True)
    b = await _book(db, 2)
    assert D(b.total_amount) == 10000
    assert b.service_details["driver_rate"] == "0"


async def test_rates_on_file_cannot_be_typed(db):
    await _driver(db)
    b = await _book(db, 2, details={"car_rate": 4000, "car_rate_file": 100})
    assert b.service_details["car_rate_file"] == "5000"
    [inv] = await _invoices(db, b.id)
    assert D(inv.discount_amount) == 2000


async def test_a_rate_below_zero_is_refused(db):
    from app.core.errors import ValidationFailedError

    await _driver(db)
    with pytest.raises(ValidationFailedError):
        await _book(db, 2, details={"driver_rate": -5})
    await db.rollback()


async def test_the_quote_shows_the_lines_the_discount_and_the_rates(db):
    from app.services import booking_factory

    await _driver(db)
    start = now() + 3 * DAY
    q = await booking_factory.quote_new(
        db, tenant_id=1, vehicle_id=1, pickup_raw=start, return_raw=start + 2 * DAY,
        service_type="pro_driver", driver_id=1, client_id=1, service_details={"car_rate": 4500})
    names = [ln["description"] for ln in q["lines"]]
    assert names[:2] == ["Car", "Driver"] and "Discount" in names
    assert q["lines"][0]["quantity"] == "2 days × 5,000"
    assert D(str(q["total"])) == 2 * 4500 + 2 * 1500
    assert D(str(q["rates"]["car_rate"])) == 4500 and D(str(q["rates"]["car_rate_file"])) == 5000


# ----------------------------------------------------- extra and fewer days
async def test_extra_days_keep_the_lower_rate(db):
    from app.services import booking_factory

    await _driver(db)
    b = await _book(db, 2, details={"car_rate": 4000})
    ret = b.scheduled_return_at
    q = await booking_factory.quote_change(db, b, new_return_raw=(ret + DAY).isoformat())
    assert D(str(q["delta_amount"])) == 4000 + 1500
    await booking_factory.apply_change(db, b, user=STAFF, new_return_raw=(ret + DAY).isoformat())
    bid = b.id
    assert await _charged(db, bid) == 3 * 4000 + 3 * 1500
    db.expire_all()
    b = await db.get(type(b), bid)
    assert b.billable_days == 3 and D(b.total_amount) == 3 * 5000 + 3 * 1500


async def test_extra_days_after_payment_go_on_an_extension_invoice_with_the_discount(db):
    from app.models.invoices import InvoiceStatus
    from app.services import booking_factory

    await _driver(db)
    b = await _book(db, 2, details={"car_rate": 4000})
    bid, ret = b.id, b.scheduled_return_at
    [inv] = await _invoices(db, bid)
    inv.amount_paid, inv.status = inv.amount_due, InvoiceStatus.paid
    await db.commit()
    b = await db.get(type(b), bid)
    await booking_factory.apply_change(db, b, user=STAFF, new_return_raw=(ret + DAY).isoformat())
    first, ext = await _invoices(db, b.id)
    assert D(first.amount_due) == 11000 and first.status == InvoiceStatus.paid
    assert ext.invoice_kind == "extension"
    assert D(ext.amount_due) == 5500 and D(ext.discount_amount) == 1000


async def test_fewer_days_take_the_discount_back(db):
    from app.services import booking_factory

    await _driver(db)
    b = await _book(db, 3, details={"car_rate": 4000})
    ret = b.scheduled_return_at
    await booking_factory.apply_change(db, b, user=STAFF, new_return_raw=(ret - DAY).isoformat(), refund=D(0))
    [inv] = await _invoices(db, b.id)
    assert D(inv.amount_due) == 2 * 4000 + 2 * 1500
    assert D(inv.discount_amount) == 2000


# ------------------------------------------------------------- Edit booking
async def test_edit_booking_changes_both_rates(db):
    from app.services.booking_edit import apply_edit, quote_edit

    await _driver(db)
    b = await _book(db, 2)
    change = {"service_details": {**b.service_details, "car_rate": 4500, "driver_rate": 2000}}
    q = await quote_edit(db, b, change)
    assert D(q["delta_amount"]) == -1000 + 1000
    await apply_edit(db, b, change, user=STAFF, refund=D(0))
    [inv] = await _invoices(db, b.id)
    assert D(inv.amount_due) == 2 * 4500 + 2 * 2000
    assert D(inv.discount_amount) == 1000


async def test_edit_booking_raising_the_car_rate_removes_the_discount(db):
    from app.services.booking_edit import apply_edit

    await _driver(db)
    b = await _book(db, 2, details={"car_rate": 4000})
    await apply_edit(db, b, {"service_details": {**b.service_details, "car_rate": 5500}}, user=STAFF)
    [inv] = await _invoices(db, b.id)
    assert D(inv.amount_due) == 2 * 5500 + 2 * 1500
    assert D(inv.discount_amount or 0) == 0


async def test_edit_booking_another_driver_takes_their_fee(db):
    from app.services.booking_edit import apply_edit

    await _driver(db)
    await _driver(db, 2, fee="2500")
    b = await _book(db, 2)
    await apply_edit(db, b, {"driver_id": 2}, user=STAFF)
    assert await _charged(db, b.id) == 2 * 5000 + 2 * 2500


async def test_edit_booking_with_nothing_new_changes_nothing(db):
    from app.services.booking_edit import apply_edit

    await _driver(db)
    b = await _book(db, 2, details={"car_rate": 4000})
    assert await apply_edit(db, b, {"service_details": {**b.service_details, "car_rate": "4000"}}, user=STAFF) == []


async def test_edit_booking_longer_dates_keep_the_lower_rate(db):
    from app.services.booking_edit import apply_edit

    await _driver(db)
    b = await _book(db, 2, details={"car_rate": 4000})
    await apply_edit(db, b, {"scheduled_return_at": b.scheduled_return_at + DAY}, user=STAFF)
    assert await _charged(db, b.id) == 3 * 4000 + 3 * 1500


async def test_edit_booking_to_self_drive_drops_the_car_discount(db):
    from app.services.booking_edit import apply_edit

    await _driver(db)
    b = await _book(db, 2, details={"car_rate": 4000})
    await apply_edit(db, b, {"service_type": "selfdrive", "driver_id": None}, user=STAFF, refund=D(0))
    [inv] = await _invoices(db, b.id)
    assert D(inv.discount_amount or 0) == 0
    assert D(inv.amount_due) == 2 * 5000


# ----------------------------------------------------------- older bookings
async def test_an_older_chauffeur_booking_keeps_its_package_price(db):
    from app.models.bookings import Booking
    from app.services import booking_factory

    await _driver(db)
    b = await _book(db, 2)
    bid = b.id
    [inv] = await _invoices(db, bid)
    inv.amount_due = D("6500")
    b = await db.get(Booking, bid)
    # As bookings were before per-day pricing: one package price, no rates kept.
    b.service_details, b.billable_days, b.total_amount, b.computed_total = {}, 1, D("6500"), D("6500")
    await db.commit()
    b = await db.get(Booking, bid)
    q = await booking_factory.quote_change(db, b, new_return_raw=(b.scheduled_return_at + DAY).isoformat())
    assert D(str(q["delta_amount"])) == 0


# ------------------------------------------------------------- the contract
async def test_contract_lines_show_car_and_driver_per_day():
    from types import SimpleNamespace

    from app.services.contract_price import price_lines

    b = SimpleNamespace(billable_days=3, daily_rate=D("5000"), service_type="pro_driver", delivery_fee=0,
                        toll_fees=0, parking_fees=0,
                        service_details={"car_rate": "4000", "car_rate_file": "5000", "driver_rate": "1500"})
    lines = price_lines(b, None, None, D("19500"))
    assert [(ln["label"], ln["detail"], ln["amount"]) for ln in lines] == [
        ("Car", "3 days × 5,000", "15000.00"), ("Driver", "3 days × 1,500", "4500.00")]


async def test_a_rate_with_a_comma_is_a_clear_error(db):
    from app.core.errors import ValidationFailedError

    await _driver(db)
    with pytest.raises(ValidationFailedError) as e:
        await _book(db, 2, details={"car_rate": "4,000"})
    assert "no commas" in e.value.response.message
    await db.rollback()


async def test_a_fee_typed_for_the_clients_own_driver_is_ignored(db):
    await _driver(db, own=True)
    b = await _book(db, 2, details={"driver_rate": 3000})
    assert D(b.total_amount) == 10000
