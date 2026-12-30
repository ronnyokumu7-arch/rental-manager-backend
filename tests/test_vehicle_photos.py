"""Car photos: add up to 4, the first is the cover, pick another cover, remove,
and another agency can never see or change them. Needs a THROWAWAY Postgres:
see tests/_realdb.py.
"""
import io
import uuid
from types import SimpleNamespace

import pytest
import pytest_asyncio
from fastapi import Request, UploadFile
from PIL import Image

from _realdb import fresh_database, requires_test_db

pytestmark = [pytest.mark.asyncio, requires_test_db]


@pytest_asyncio.fixture
async def db():
    import app.models.airport_transfer  # noqa: F401  (Booking refers to it by name)

    async with fresh_database(["tenants", "users", "vehicles", "vehicle_photos"]) as (session, _engine):
        from app.models.tenants import Tenant
        from app.models.vehicles import Vehicle

        for t in (1, 2):
            session.add(Tenant(id=t, name=f"Agency {t}", email=f"agency{t}@example.test"))
        await session.commit()
        from app.models.users import User, UserRole

        for t in (1, 2):
            session.add(User(id=t * 100, tenant_id=t, email=f"staff{t}@example.test", full_name=f"Staff {t}",
                             role=UserRole.tenant_staff, password_hash="x"))
        await session.commit()
        session.add(Vehicle(id=10, tenant_id=1, make="Toyota", model="Prado", year=2019, plate_number="KDA 001A"))
        await session.commit()
        yield session


@pytest.fixture
def storage(monkeypatch):
    from app.routers.vehicle import photos

    state = SimpleNamespace(stored=[], deleted=[])

    async def fake_upload(file, tenant_id, category="default"):
        url = f"https://files.test/api/v1/files/tenant_{tenant_id}/{category}/{uuid.uuid4().hex}.jpg"
        state.stored.append((category, url))
        return url

    async def no_cache(*_a, **_k):
        return None

    monkeypatch.setattr(photos, "upload_file", fake_upload)
    monkeypatch.setattr(photos, "delete_file", lambda url, tenant_id: state.deleted.append((tenant_id, url)))
    monkeypatch.setattr(photos, "invalidate_vehicle_cache", no_cache)
    return state


def _photo(content_type="image/png") -> UploadFile:
    buf = io.BytesIO()
    Image.new("RGB", (16, 16), (200, 30, 30)).save(buf, "PNG")
    buf.seek(0)
    return UploadFile(filename="car.png", file=buf, headers={"content-type": content_type})


def _request() -> Request:
    return Request({"type": "http", "method": "POST", "path": "/", "headers": [], "client": ("127.0.0.1", 1)})


def _staff(tenant_id: int):
    from app.models.users import UserRole

    return SimpleNamespace(id=tenant_id * 100, role=UserRole.tenant_staff, tenant_id=tenant_id)


async def test_first_photo_is_the_cover_and_cover_can_change(db, storage):
    from app.routers.vehicle import photos

    me = _staff(1)
    out = await photos.add_vehicle_photo(_request(), 10, _photo(), db=db, current_user=me)
    out = await photos.add_vehicle_photo(_request(), 10, _photo(), db=db, current_user=me)
    assert [p.is_cover for p in out] == [True, False]
    assert all(category == "vehicle" for category, _ in storage.stored)

    out = await photos.set_vehicle_cover_photo(10, out[1].id, db=db, current_user=me)
    assert out[0].id != out[1].id and out[0].is_cover and [p.position for p in out] == [0, 1]
    second = out[0].id

    out = await photos.remove_vehicle_photo(10, second, db=db, current_user=me)
    assert len(out) == 1 and out[0].is_cover
    assert storage.deleted and storage.deleted[0][0] == 1


async def test_only_photos_and_at_most_four(db, storage):
    from app.core.errors import BadRequestError
    from app.routers.vehicle import photos

    me = _staff(1)
    with pytest.raises(BadRequestError, match="photo"):
        await photos.add_vehicle_photo(_request(), 10, _photo("application/pdf"), db=db, current_user=me)
    for _ in range(4):
        await photos.add_vehicle_photo(_request(), 10, _photo(), db=db, current_user=me)
    with pytest.raises(BadRequestError, match="up to 4"):
        await photos.add_vehicle_photo(_request(), 10, _photo(), db=db, current_user=me)


async def test_a_car_that_had_more_keeps_them_but_takes_no_more(db, storage):
    # Cars could have 8 before the limit became 4 (2026-12-30): nothing is removed.
    from app.core.errors import BadRequestError
    from app.models.vehicle_photo import VehiclePhoto
    from app.routers.vehicle import photos

    for i in range(6):
        db.add(VehiclePhoto(tenant_id=1, vehicle_id=10, url=f"https://example.test/old{i}.png", position=i))
    await db.commit()
    me = _staff(1)
    assert len(await photos.list_vehicle_photos(10, db=db, current_user=me)) == 6
    with pytest.raises(BadRequestError, match="up to 4"):
        await photos.add_vehicle_photo(_request(), 10, _photo(), db=db, current_user=me)
    out = await photos.remove_vehicle_photo(10, (await photos.list_vehicle_photos(10, db=db, current_user=me))[-1].id,
                                            db=db, current_user=me)
    assert len(out) == 5  # removing still works


async def test_another_agency_cannot_see_add_or_remove(db, storage):
    from app.core.errors import AppException
    from app.routers.vehicle import photos

    out = await photos.add_vehicle_photo(_request(), 10, _photo(), db=db, current_user=_staff(1))
    other = _staff(2)
    for call in (
        photos.list_vehicle_photos(10, db=db, current_user=other),
        photos.add_vehicle_photo(_request(), 10, _photo(), db=db, current_user=other),
        photos.remove_vehicle_photo(10, out[0].id, db=db, current_user=other),
        photos.set_vehicle_cover_photo(10, out[0].id, db=db, current_user=other),
    ):
        with pytest.raises(AppException):
            await call
    assert len(await photos.list_vehicle_photos(10, db=db, current_user=_staff(1))) == 1
    assert storage.deleted == []


async def test_photo_of_another_car_is_not_found(db, storage):
    from app.core.errors import NotFoundError
    from app.models.vehicles import Vehicle
    from app.routers.vehicle import photos

    db.add(Vehicle(id=11, tenant_id=1, make="Mazda", model="CX-5", year=2018, plate_number="KDB 002B"))
    await db.commit()
    out = await photos.add_vehicle_photo(_request(), 10, _photo(), db=db, current_user=_staff(1))
    with pytest.raises(NotFoundError):
        await photos.remove_vehicle_photo(11, out[0].id, db=db, current_user=_staff(1))
