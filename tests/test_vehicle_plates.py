"""One plate, one car per agency (bug 2026-12-24: "KAA 001A" and "KAA001A" became two cars).
Needs a THROWAWAY Postgres: see tests/_realdb.py.
"""
import inspect
from types import SimpleNamespace

import pytest
import pytest_asyncio
from fastapi import Request

from _realdb import fresh_database, requires_test_db

pytestmark = [pytest.mark.asyncio, requires_test_db]


@pytest_asyncio.fixture
async def db():
    import app.models.airport_transfer  # noqa: F401  (Booking refers to it by name)

    async with fresh_database(["tenants", "users", "vehicles"], autoflush=False) as (session, _engine):
        from app.models.tenants import Tenant
        from app.models.vehicles import Vehicle

        for t in (1, 2):
            session.add(Tenant(id=t, name=f"Agency {t}", email=f"agency{t}@example.test"))
        await session.commit()
        session.add_all([
            Vehicle(id=10, tenant_id=1, make="Toyota", model="Axio", year=2018, plate_number="KDA 001A"),
            Vehicle(id=11, tenant_id=1, make="Mazda", model="Demio", year=2017, plate_number="KBB 002B",
                    is_archived=True),
            Vehicle(id=12, tenant_id=1, make="Honda", model="Fit", year=2016, plate_number="KCC 003C"),
            Vehicle(id=20, tenant_id=2, make="Toyota", model="Vitz", year=2015, plate_number="KDD 004D"),
        ])
        await session.commit()
        yield session


@pytest.mark.parametrize("typed", ["KDA 001A", "kda001a", "  KDA  001 A "])
async def test_same_plate_written_differently_is_refused(db, typed):
    from app.core.errors import ConflictError
    from app.services.vehicle_plates import assert_plate_free

    with pytest.raises(ConflictError) as err:
        await assert_plate_free(db, 1, typed)
    assert "KDA 001A is already in your fleet" in err.value.response.message


async def test_archived_car_says_restore_it(db):
    from app.core.errors import ConflictError
    from app.services.vehicle_plates import assert_plate_free

    with pytest.raises(ConflictError) as err:
        await assert_plate_free(db, 1, "KBB002B")
    assert "archived" in err.value.response.message


async def test_other_agencies_and_new_plates_are_fine(db):
    from app.services.vehicle_plates import assert_plate_free

    await assert_plate_free(db, 1, "KDD 004D")       # another agency's car
    await assert_plate_free(db, 1, "KEE 005E")       # a new car
    await assert_plate_free(db, 1, "kda001a", exclude_vehicle_id=10)   # the car itself


def _request() -> Request:
    # Own address: the limiter's in-memory allowance is per address.
    return Request({"type": "http", "method": "PATCH", "path": "/", "headers": [], "client": ("10.66.0.21", 1)})


def _staff():
    from app.models.users import UserRole

    return SimpleNamespace(id=100, role=UserRole.tenant_staff, tenant_id=1)


async def test_editing_a_plate_onto_another_car_is_refused(db):
    from app.core.errors import ConflictError
    from app.routers.vehicle.management import update_vehicle
    from app.schemas.vehicle import VehicleUpdate

    with pytest.raises(ConflictError):
        await update_vehicle(_request(), 12, VehicleUpdate(plate_number="kda001a"), db=db, current_user=_staff())
    await db.rollback()


async def test_tidying_a_cars_own_plate_is_fine(db):
    from app.models.vehicles import Vehicle
    from app.routers.vehicle.management import update_vehicle
    from app.schemas.vehicle import VehicleUpdate

    await update_vehicle(_request(), 10, VehicleUpdate(plate_number="kda001a"), db=db, current_user=_staff())
    db.expire_all()
    assert (await db.get(Vehicle, 10)).plate_number == "KDA001A"


def test_adding_a_car_checks_the_plate():
    from app.routers.vehicle import management

    assert "assert_plate_free" in inspect.getsource(management.create_vehicle)
