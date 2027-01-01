"""A driver drives one car at a time (2027-01-01), and a new booking no longer logs a
"New Client Added" entry (that entry now comes from adding a client).

Needs a THROWAWAY Postgres: see tests/_realdb.py.
"""
from datetime import timedelta
from decimal import Decimal as D

import pytest
from sqlalchemy import func, select

from _realdb import requires_test_db
from test_trips_by_staff_realdb import STAFF, db, now  # noqa: F401

pytestmark = [pytest.mark.asyncio, requires_test_db]
H = lambda h: timedelta(hours=h)  # noqa: E731


async def _driver(db, did=1, name="Peter Kamau"):
    from app.models.drivers import Driver, DriverEmploymentType

    db.add(Driver(id=did, tenant_id=1, full_name=name, phone=f"+25471100000{did}", id_number=f"D{did}",
                  dl_number=f"DL{did}", employment_type=DriverEmploymentType.in_house, daily_fee=D("1500")))
    await db.commit()


async def _book(db, pickup, ret, *, car=1, client=1, driver=1):
    from app.schemas.booking import BookingCreate
    from app.services import booking_factory

    made = await booking_factory.create_booking(db, BookingCreate(
        client_id=client, vehicle_id=car, pickup_at=pickup, scheduled_return_at=ret,
        service_type="pro_driver", driver_id=driver), STAFF)
    return made.id


async def test_a_driver_cannot_drive_two_cars_at_once(db):
    from app.core.errors import ConflictError

    await _driver(db)
    start = now() + timedelta(days=3)
    await _book(db, start, start + timedelta(days=2), car=1)
    with pytest.raises(ConflictError) as e:
        await _book(db, start + H(5), start + timedelta(days=1), car=2, client=2)
    assert e.value.response.title == "Driver Already Booked"
    assert "Peter Kamau is already driving KAA 001A" in e.value.response.message
    await db.rollback()
    # Right after the first trip ends is fine.
    await _book(db, start + timedelta(days=2), start + timedelta(days=3), car=2, client=2)


async def test_another_driver_at_the_same_time_is_fine(db):
    await _driver(db)
    await _driver(db, 2, "Ann Wambui")
    start = now() + timedelta(days=3)
    await _book(db, start, start + timedelta(days=2), car=1)
    await _book(db, start + H(5), start + timedelta(days=1), car=2, client=2, driver=2)


async def test_an_unconfirmed_booking_frees_its_driver_after_pickup(db):
    from app.models.bookings import Booking, BookingStatus

    await _driver(db)
    first = await _book(db, now() + H(1), now() + timedelta(days=2), car=1)
    b = await db.get(Booking, first)
    b.status, b.pickup_at, b.start_date = BookingStatus.pending, now() - H(2), now() - H(2)
    await db.commit()
    await _book(db, now() + H(3), now() + timedelta(days=1), car=2, client=2)


async def test_a_late_trip_keeps_its_driver(db):
    from app.core.errors import ConflictError
    from app.models.bookings import Booking, BookingStatus

    await _driver(db)
    first = await _book(db, now() + H(1), now() + H(30), car=1)
    b = await db.get(Booking, first)
    b.status = BookingStatus.active
    b.pickup_at = b.start_date = now() - timedelta(days=2)
    b.scheduled_return_at = b.end_date = now() - H(1)          # due back an hour ago, still out
    await db.commit()
    with pytest.raises(ConflictError):                          # a pickup within the hour, like a late car
        await _book(db, now() + timedelta(minutes=20), now() + timedelta(days=1), car=2, client=2)
    await db.rollback()


async def test_moving_dates_onto_the_drivers_other_trip_is_refused(db):
    from app.core.errors import ConflictError
    from app.models.bookings import Booking
    from app.services import booking_factory

    await _driver(db)
    start = now() + timedelta(days=3)
    await _book(db, start, start + timedelta(days=2), car=1)
    second = await _book(db, start + timedelta(days=5), start + timedelta(days=6), car=2, client=2)
    b = await db.get(Booking, second)
    with pytest.raises(ConflictError) as e:
        await booking_factory.quote_change(db, b, new_pickup_raw=(start + timedelta(days=1)).isoformat())
    assert e.value.response.title == "Driver Already Booked"
    await db.rollback()


async def test_a_new_booking_logs_no_new_client_entry(db):
    from app.models.activity_log import ActivityLog

    await _driver(db)
    await _book(db, now() + timedelta(days=3), now() + timedelta(days=4), car=1)
    made = (await db.execute(select(func.count(ActivityLog.id)).where(ActivityLog.action == "create_client"))).scalar()
    assert made == 0


async def test_edit_booking_refuses_a_driver_who_is_busy(db):
    from app.core.errors import ConflictError
    from app.models.bookings import Booking
    from app.services.booking_edit import quote_edit

    await _driver(db)
    await _driver(db, 2, "Ann Wambui")
    start = now() + timedelta(days=3)
    await _book(db, start, start + timedelta(days=2), car=1)
    second = await _book(db, start + H(5), start + timedelta(days=1), car=2, client=2, driver=2)
    with pytest.raises(ConflictError) as e:
        await quote_edit(db, await db.get(Booking, second), {"driver_id": 1})
    assert e.value.response.title == "Driver Already Booked"
    await db.rollback()


async def test_adding_a_client_logs_new_client_added(db, monkeypatch):
    from fastapi import Request
    from app.models.activity_log import ActivityLog
    from app.routers.client import management
    from app.schemas.client import ClientCreate

    async def quiet(*_a, **_k):
        return None

    from sqlalchemy import text

    await db.execute(text("SELECT setval('clients_id_seq', 100)"))
    await db.commit()
    monkeypatch.setattr(management, "invalidate_client_cache", quiet)
    monkeypatch.setattr(management.ClientTaskService, "on_client_created", quiet)
    request = Request({"type": "http", "method": "POST", "path": "/", "headers": [], "client": ("127.0.0.1", 1)})
    user = type("U", (), {"id": 100, "tenant_id": 1, "full_name": "Mary"})()
    scope = type("S", (), {"tenant_id": 1})()
    made = await management.create_client(
        request, ClientCreate(first_name="Lucy", last_name="Achieng", phone="+254722000999", id_number="ID999"),
        db=db, current_user=user, scope=scope)
    rows = (await db.execute(select(ActivityLog).where(ActivityLog.action == "create_client"))).scalars().all()
    assert [(r.target_id, r.label) for r in rows] == [(made.id, "New Client Added")]


async def test_confirming_later_checks_the_driver_is_still_free(db):
    from app.core.errors import ConflictError
    from app.models.bookings import Booking, BookingStatus
    from app.services.booking_lifecycle import BookingLifecycleService

    await _driver(db)
    first = await _book(db, now() + H(1), now() + timedelta(days=2), car=1)
    b = await db.get(Booking, first)
    b.status, b.pickup_at, b.start_date = BookingStatus.pending, now() - H(2), now() - H(2)
    await db.commit()
    await _book(db, now() + H(3), now() + timedelta(days=1), car=2, client=2)   # takes the freed driver
    with pytest.raises(ConflictError) as e:
        await BookingLifecycleService.confirm(db, first, STAFF)
    assert e.value.response.title == "Driver Taken Meanwhile"
    await db.rollback()
