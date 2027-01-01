"""Edit booking, the details (2027-01-01): the delivery fee and airport tolls and
parking move the price; notes and a mistyped mileage never do; a finished trip
only takes places, notes and mileage. Same booking as test_booking_edit
(3 days x 5,000 + 2,000 delivery = 17,000).

Needs a THROWAWAY Postgres: see tests/_realdb.py.
"""
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D

import pytest
from sqlalchemy import select

from _realdb import requires_test_db
from test_booking_edit import _edit, _invoice, _invoices, _live_total, _no_cache, _paid, _quote, _set  # noqa: F401
from test_contract_price import RETURN, _load, _sign, _versions, db  # noqa: F401

pytestmark = [pytest.mark.asyncio, requires_test_db]


@pytest.fixture(autouse=True)
def _no_partner_sync(monkeypatch):
    """A running trip's partner record isn't in these tables; test_partner_* covers it."""
    from app.services import booking_edit

    async def nothing(_db, _booking):
        return None

    monkeypatch.setattr(booking_edit, "sync_trip", nothing)


async def _finished(db, **fields):
    from app.models.bookings import Booking, BookingStatus

    start = datetime.now(timezone.utc) - timedelta(days=4)
    await _set(db, Booking, 1, status=BookingStatus.completed, pickup_at=start, start_date=start,
               actual_return_at=start + timedelta(days=3), **fields)


async def test_a_higher_delivery_fee_raises_the_price_and_the_invoice(db):
    await _invoice(db)
    q = await _quote(db, delivery_fee=D("3500"))
    assert (q.price_before, q.price_after, q.delta_amount) == (D("17000"), D("18500"), D("1500"))
    b = await _edit(db, delivery_fee=D("3500"))
    assert (b.delivery_fee, b.total_amount, b.computed_total) == (D("3500"), D("18500"), D("18500"))
    assert _live_total(await _invoices(db)) == D("18500")


async def test_a_delivery_fee_added_after_payment_gets_its_own_invoice_that_says_why(db):
    await _invoice(db)
    await _paid(db, "17000")
    b = await _edit(db, delivery_fee=D("2500"))
    assert b.total_amount == D("17500")
    extra = [i for i in await _invoices(db) if i.invoice_kind == "extension"]
    assert len(extra) == 1 and extra[0].amount_due == D("500")
    assert extra[0].notes == "Delivery fee changed from KES 2,000 to KES 2,500."


async def test_removing_the_delivery_fee_lowers_the_price(db):
    await _invoice(db)
    b = await _edit(db, delivery_fee=D("0"))
    assert b.total_amount == D("15000") and _live_total(await _invoices(db)) == D("15000")


async def test_airport_tolls_and_parking_move_the_price(db):
    from app.models.bookings import Booking
    from app.models.vehicles import Vehicle

    await _set(db, Vehicle, 1, supports_airport_transfer=True, airport_transfer_base_rate=D("3000"))
    await _set(db, Booking, 1, service_type="airport_transfer", daily_rate=D("3000"), billable_days=1,
               total_amount=D("5000"), computed_total=D("5000"))
    await _invoice(db, amount_due=D("5000"))
    b = await _edit(db, toll_fees=D("400"), parking_fees=D("300"))
    assert (b.toll_fees, b.parking_fees, b.total_amount) == (D("400"), D("300"), D("5700"))
    assert _live_total(await _invoices(db)) == D("5700")


async def test_self_drive_tolls_and_parking_move_the_price(db):
    """A delivery run on the expressway, parking at JKIA: the client pays them (2027-01-01)."""
    await _invoice(db)
    b = await _edit(db, toll_fees=D("500"), parking_fees=D("300"))
    assert (b.toll_fees, b.parking_fees, b.total_amount) == (D("500"), D("300"), D("17800"))
    assert _live_total(await _invoices(db)) == D("17800")
    b = await _edit(db, scheduled_return_at=RETURN + timedelta(days=1))   # a day more: the fees stay once
    assert b.total_amount == D("22800")


async def test_tolls_are_refused_on_chauffeur_and_wedding_bookings(db):
    from app.core.errors import BadRequestError
    from app.models.bookings import Booking

    await _set(db, Booking, 1, service_type="wedding")
    with pytest.raises(BadRequestError) as e:
        await _edit(db, toll_fees=D("500"))
    assert e.value.response.title == "Not for This Booking Type"


def test_a_new_self_drive_booking_charges_tolls_and_parking():
    from types import SimpleNamespace

    from app.services.booking_factory import _price

    car = SimpleNamespace(daily_rate=D("5000"))
    pickup = datetime(2027, 2, 1, 10, tzinfo=timezone.utc)
    price = _price(service_type="selfdrive", vehicle=car, driver=None, pickup=pickup, ret=pickup + timedelta(days=2),
                   service_details={}, toll_fees=D("500"), parking_fees=D("300"), delivery_fee=D("1000"))
    assert price["computed_total"] == D("11800")
    assert [(l["description"], D(l["amount"])) for l in price["lines"]][1:] == [
        ("Toll Fees", D("500")), ("Parking Fees", D("300")), ("Delivery Fee", D("1000"))]


async def test_notes_never_touch_the_price_or_the_signature(db):
    await _invoice(db)
    await _sign(db)
    b = await _edit(db, notes="  Client calls on landing.  ")
    assert b.notes == "Client calls on landing." and b.total_amount == D("17000")
    assert not await _versions(db)
    b = await _edit(db, notes="   ")
    assert b.notes is None


async def test_a_finished_trip_takes_places_notes_and_mileage_only(db):
    from app.core.errors import ConflictError
    from app.models.vehicles import Vehicle

    await _invoice(db)
    await _finished(db, pickup_mileage=1000, return_mileage=1500)
    await _set(db, Vehicle, 1, current_mileage=1500)
    for change in ({"vehicle_id": 2}, {"client_id": 1, "delivery_fee": D("0")},
                   {"scheduled_return_at": RETURN + timedelta(days=1)}, {"service_type": "wedding"}):
        with pytest.raises(ConflictError) as e:
            await _edit(db, **change)
        assert e.value.response.title == "Trip Finished"
        await db.rollback()
    b = await _edit(db, destination="Naivasha", notes="Came back clean", return_mileage=1450)
    assert (b.destination, b.notes, b.return_mileage, b.total_amount) == ("Naivasha", "Came back clean", 1450,
                                                                          D("17000"))
    assert (await db.get(Vehicle, 1)).current_mileage == 1450          # the car's reading follows


async def test_mileage_fixed_on_an_older_trip_leaves_the_car_alone(db):
    from app.models.bookings import Booking, BookingStatus
    from app.models.vehicles import Vehicle

    await _finished(db, pickup_mileage=1000, return_mileage=1500)
    later = datetime.now(timezone.utc) - timedelta(hours=5)
    db.add(Booking(id=2, booking_number="B2", tenant_id=1, client_id=1, vehicle_id=1, status=BookingStatus.active,
                   service_type="selfdrive", start_date=later, pickup_at=later, end_date=later + timedelta(days=1),
                   scheduled_return_at=later + timedelta(days=1), total_amount=D("5000"), pickup_mileage=1500))
    await db.commit()
    await _set(db, Vehicle, 1, current_mileage=1500)
    b = await _edit(db, return_mileage=1490)
    assert b.return_mileage == 1490 and (await db.get(Vehicle, 1)).current_mileage == 1500


async def test_mileage_must_add_up_and_exist_first(db):
    from app.core.errors import BadRequestError, ValidationFailedError
    from app.models.bookings import Booking, BookingStatus

    with pytest.raises(BadRequestError):                                # not started: nothing to fix
        await _edit(db, pickup_mileage=900)
    await db.rollback()
    start = datetime.now(timezone.utc) - timedelta(hours=3)
    await _set(db, Booking, 1, status=BookingStatus.active, pickup_at=start, start_date=start, pickup_mileage=1000)
    with pytest.raises(BadRequestError):                                # not checked in yet
        await _edit(db, return_mileage=1200)
    await db.rollback()
    b = await _edit(db, pickup_mileage=980)
    assert b.pickup_mileage == 980
    await _finished(db, pickup_mileage=1000, return_mileage=1500)
    with pytest.raises(ValidationFailedError):
        await _edit(db, pickup_mileage=1600)


async def test_an_archived_booking_cannot_be_edited(db):
    from app.core.errors import BadRequestError
    from app.models.bookings import Booking

    await _set(db, Booking, 1, is_archived=True)
    with pytest.raises(BadRequestError) as e:
        await _edit(db, notes="x")
    assert e.value.response.title == "Booking Archived"


async def test_history_names_the_fee_notes_and_mileage(db):
    from app.models.activity_log import ActivityLog

    await _invoice(db)
    await _edit(db, delivery_fee=D("0"), notes="Child seat")
    await _finished(db, pickup_mileage=1000, return_mileage=1500)
    await _edit(db, return_mileage=1450)
    logs = (await db.execute(select(ActivityLog).where(ActivityLog.action == "update_booking")
                             .order_by(ActivityLog.id))).scalars().all()
    assert "Delivery fee removed. Notes changed." in logs[0].summary["headline"]
    assert "Mileage back fixed from 1500 km to 1450 km" in logs[1].summary["headline"]
