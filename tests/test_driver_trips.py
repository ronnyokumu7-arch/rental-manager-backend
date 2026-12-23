"""A driver's trips on their profile page: only their own bookings, newest first,
no archived ones, and nothing for another agency. Needs a THROWAWAY Postgres:
see tests/_realdb.py.
"""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace

import pytest
import pytest_asyncio
from fastapi import Request

from _realdb import fresh_database, requires_test_db

pytestmark = [pytest.mark.asyncio, requires_test_db]
NOW = datetime.now(timezone.utc)


def _request() -> Request:
    return Request({"type": "http", "method": "GET", "path": "/", "headers": [], "client": ("127.0.0.1", 1)})


def _staff(tenant_id: int):
    from app.models.users import UserRole

    return SimpleNamespace(id=tenant_id * 100, role=UserRole.tenant_staff, tenant_id=tenant_id)


@pytest_asyncio.fixture
async def db():
    import app.models.airport_transfer  # noqa: F401  (Booking refers to it by name)

    async with fresh_database(["tenants", "clients", "vehicles", "drivers", "bookings"]) as (session, _engine):
        from app.models.bookings import Booking, BookingStatus
        from app.models.clients import Client, ClientStatus
        from app.models.drivers import Driver, DriverEmploymentType, DriverPayMode, DriverStatus
        from app.models.tenants import Tenant
        from app.models.vehicles import Vehicle

        for t in (1, 2):
            session.add(Tenant(id=t, name=f"Agency {t}", email=f"agency{t}@example.test"))
        await session.commit()
        for i, t in ((1, 1), (2, 2)):
            session.add(Client(id=i, tenant_id=t, status=ClientStatus.active, first_name="C", last_name=str(i),
                               full_name=f"Client {i}", phone=f"+25470000000{i}", id_type="national_id", id_number=f"ID{i}"))
            session.add(Vehicle(id=i, tenant_id=t, make="Toyota", model="Axio", year=2018, plate_number=f"KAA 00{i}A"))
        for did, t in ((1, 1), (2, 1), (3, 2)):
            session.add(Driver(id=did, tenant_id=t, full_name=f"Driver {did}", phone=f"+25471100000{did}",
                               id_number=f"DID{did}", dl_number=f"DL{did}", employment_type=DriverEmploymentType.in_house,
                               status=DriverStatus.available, pay_mode=DriverPayMode.commission))
        await session.commit()

        def booking(bid, driver, t, status, days_from_now, archived=False):
            start = NOW + timedelta(days=days_from_now)
            return Booking(id=bid, booking_number=f"B{bid}", tenant_id=t, client_id=t, vehicle_id=t, driver_id=driver,
                           status=status, service_type="chauffeur", start_date=start, end_date=start + timedelta(days=2),
                           total_amount=Decimal("9000"), is_archived=archived)

        session.add_all([
            booking(1, 1, 1, BookingStatus.completed, -30),
            booking(2, 1, 1, BookingStatus.confirmed, 5),
            booking(3, 1, 1, BookingStatus.completed, -60, archived=True),  # hidden
            booking(4, 2, 1, BookingStatus.completed, -10),  # another driver
            booking(5, 3, 2, BookingStatus.completed, -10),  # another agency
            booking(6, None, 1, BookingStatus.confirmed, 3),  # no driver
        ])
        await session.commit()
        yield session


async def test_only_this_drivers_trips_newest_first(db):
    from app.routers.drivers import list_driver_trips

    out = await list_driver_trips(_request(), 1, db=db, current_user=_staff(1))
    assert [t.id for t in out] == [2, 1]
    assert out[0].vehicle_name == "Toyota Axio" and out[0].client_name == "Client 1"
    assert not hasattr(out[0], "total_amount")


async def test_another_agency_gets_nothing(db):
    from app.core.errors import AppException
    from app.routers.drivers import list_driver_trips

    with pytest.raises(AppException):
        await list_driver_trips(_request(), 1, db=db, current_user=_staff(2))
    with pytest.raises(AppException):
        await list_driver_trips(_request(), 3, db=db, current_user=_staff(1))
