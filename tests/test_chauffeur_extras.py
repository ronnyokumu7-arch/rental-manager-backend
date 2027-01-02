"""Chauffeur extra hours, nights away and end-of-trip overtime (user decisions 2027-01-02):
the fixed 24-hour fee is replaced by nights × the driver's Night allowance; extra hours
agreed up front × the driver's Overtime per hour; both rates prefilled from the driver
and editable; staff always type the counts; a client's own driver has none; never a
discount. Overtime found at the end of the trip is an "Overtime" check-in charge.

Needs a THROWAWAY Postgres: see tests/_realdb.py.
"""
from datetime import timedelta
from decimal import Decimal as D

import pytest

from _realdb import requires_test_db
from test_chauffeur_pricing import _book, _charged, _invoices
from test_trips_by_staff_realdb import STAFF, db, now  # noqa: F401

pytestmark = [pytest.mark.asyncio, requires_test_db]
DAY = timedelta(days=1)


async def _driver(db, did=1, *, fee="1500", overtime="500", night="2000", own=False):
    from app.models.drivers import Driver, DriverEmploymentType

    db.add(Driver(id=did, tenant_id=1, full_name=f"Driver {did}", phone=f"+25471100000{did}", id_number=f"D{did}",
                  dl_number=f"DL{did}", daily_fee=D(fee), overtime_hourly_fee=D(overtime),
                  night_accommodation_fee=D(night), client_id=1 if own else None,
                  employment_type=DriverEmploymentType.client if own else DriverEmploymentType.in_house))
    await db.commit()


# ------------------------------------------------------------- new bookings
async def test_hours_and_nights_at_the_drivers_rates(db):
    await _driver(db)
    b = await _book(db, 2, details={"extra_hours": 3, "nights": 2})
    assert D(b.total_amount) == 2 * 5000 + 2 * 1500 + 3 * 500 + 2 * 2000
    d = b.service_details
    assert (d["overtime_rate"], d["night_rate"], d["extra_hours"], d["nights"]) == ("500", "2000", 3, 2)
    [inv] = await _invoices(db, b.id)
    assert D(inv.amount_due) == 18500 and D(inv.discount_amount or 0) == 0


async def test_typed_rates_win_and_are_never_a_discount(db):
    await _driver(db)
    b = await _book(db, 2, details={"extra_hours": "2", "overtime_rate": 300, "nights": 1, "night_rate": "1000"})
    assert D(b.total_amount) == 13000 + 2 * 300 + 1000
    [inv] = await _invoices(db, b.id)
    assert D(inv.discount_amount or 0) == 0


async def test_no_hours_or_nights_no_lines(db):
    from app.services import booking_factory

    await _driver(db)
    start = now() + 3 * DAY
    q = await booking_factory.quote_new(
        db, tenant_id=1, vehicle_id=1, pickup_raw=start, return_raw=start + 2 * DAY,
        service_type="pro_driver", driver_id=1, client_id=1, service_details={})
    assert [ln["description"] for ln in q["lines"]] == ["Car", "Driver"]
    q = await booking_factory.quote_new(
        db, tenant_id=1, vehicle_id=1, pickup_raw=start, return_raw=start + 2 * DAY,
        service_type="pro_driver", driver_id=1, client_id=1, service_details={"extra_hours": 1, "nights": 2})
    lines = {ln["description"]: ln for ln in q["lines"]}
    assert lines["Extra hours"]["quantity"] == "1 hour × 500"
    assert lines["Driver nights away"]["quantity"] == "2 nights × 2,000"
    assert D(str(q["rates"]["overtime_rate"])) == 500 and D(str(q["rates"]["night_rate"])) == 2000


async def test_the_clients_own_driver_has_no_hours_or_nights(db):
    await _driver(db, own=True)
    b = await _book(db, 2, details={"extra_hours": 3, "nights": 2, "night_rate": 900})
    assert D(b.total_amount) == 10000


async def test_half_hours_are_refused(db):
    from app.core.errors import ValidationFailedError

    await _driver(db)
    with pytest.raises(ValidationFailedError) as e:
        await _book(db, 2, details={"extra_hours": "1.5"})
    assert "whole number" in e.value.response.message
    await db.rollback()


async def test_extra_days_do_not_charge_the_nights_again(db):
    from app.services import booking_factory

    await _driver(db)
    b = await _book(db, 2, details={"extra_hours": 3, "nights": 2})
    ret = b.scheduled_return_at
    q = await booking_factory.quote_change(db, b, new_return_raw=(ret + DAY).isoformat())
    assert D(str(q["delta_amount"])) == 5000 + 1500


# ------------------------------------------------------------- Edit booking
async def test_edit_booking_adds_nights(db):
    from app.services.booking_edit import apply_edit, quote_edit

    await _driver(db)
    b = await _book(db, 2)
    change = {"service_details": {"nights": 2}}
    q = await quote_edit(db, b, change)
    assert D(q["delta_amount"]) == 4000
    await apply_edit(db, b, change, user=STAFF, refund=D(0))
    assert await _charged(db, b.id) == 13000 + 4000


async def test_edit_booking_another_driver_brings_their_rates(db):
    from app.services.booking_edit import apply_edit

    await _driver(db)
    await _driver(db, 2, fee="2500", overtime="800", night="3000")
    b = await _book(db, 2, details={"extra_hours": 1, "nights": 1})
    await apply_edit(db, b, {"driver_id": 2}, user=STAFF, refund=D(0))
    assert await _charged(db, b.id) == 2 * 5000 + 2 * 2500 + 800 + 3000


async def test_edit_booking_keeps_a_typed_night_rate(db):
    from app.services.booking_edit import apply_edit

    await _driver(db)
    b = await _book(db, 2, details={"nights": 1, "night_rate": 1000})
    await apply_edit(db, b, {"scheduled_return_at": b.scheduled_return_at + DAY}, user=STAFF)
    assert await _charged(db, b.id) == 3 * 5000 + 3 * 1500 + 1000


async def test_a_booking_priced_before_keeps_its_details(db):
    """Made per day before the overtime and night rates were kept: an edit of its dates
    doesn't add them, and its extra hours stay at the driver's overtime fee."""
    from app.models.bookings import Booking
    from app.services.booking_edit import apply_edit

    await _driver(db)
    b = await _book(db, 2, details={"extra_hours": 2})
    bid = b.id
    b.service_details = {k: v for k, v in b.service_details.items() if k not in ("overtime_rate", "night_rate")}
    await db.commit()
    b = await db.get(Booking, bid)
    await apply_edit(db, b, {"scheduled_return_at": b.scheduled_return_at + DAY}, user=STAFF)
    db.expire_all()
    b = await db.get(Booking, bid)
    assert "overtime_rate" not in b.service_details and "night_rate" not in b.service_details
    assert await _charged(db, bid) == 3 * 5000 + 3 * 1500 + 2 * 500


# ------------------------------------------------------- documents and check-in
async def test_contract_lines_show_hours_and_nights():
    from types import SimpleNamespace

    from app.services.contract_price import price_lines

    b = SimpleNamespace(billable_days=2, daily_rate=D("5000"), service_type="pro_driver", delivery_fee=0,
                        toll_fees=0, parking_fees=0,
                        service_details={"car_rate": "5000", "car_rate_file": "5000", "driver_rate": "1500",
                                         "overtime_rate": "500", "night_rate": "2000", "extra_hours": 3,
                                         "nights": 2})
    lines = price_lines(b, None, None, D("18500"))
    assert [(ln["label"], ln["detail"], ln["amount"]) for ln in lines] == [
        ("Car", "2 days × 5,000", "10000.00"), ("Driver", "2 days × 1,500", "3000.00"),
        ("Extra hours", "3 hours × 500", "1500.00"), ("Driver nights away", "2 nights × 2,000", "4000.00")]


async def test_the_old_24_hour_fee_still_prices_its_bookings():
    from datetime import datetime, timezone

    from app.services import chauffeur

    d = {"car_rate": "5000", "car_rate_file": "5000", "driver_rate": "1500", "accommodation_fee": 5000}
    start = datetime(2027, 2, 1, 8, tzinfo=timezone.utc)
    p = chauffeur.price(start, start + DAY, chauffeur.rates(d), d)
    assert p.gross == 6500 + 5000


async def test_overtime_is_a_check_in_charge():
    from app.services.checkin import clean_charges

    [c] = clean_charges([{"kind": "overtime", "amount": "1500", "note": "3 hours × KES 500"}])
    assert c.label == "Overtime" and c.amount == D("1500.00")
