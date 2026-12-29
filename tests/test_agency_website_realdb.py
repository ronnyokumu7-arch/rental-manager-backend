"""Agency website against a real database WITH the live row security.

Needs WEBSITE_TEST_DATABASE_URL: a local throwaway *test* database built from
the live structure (pg_restore --schema-only) and migrated to head, connecting
as a NON-superuser that owns the tables (FORCE ROW LEVEL SECURITY applies).
Rows are added under system context and removed again afterwards.
"""
import os
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from tests._realdb import is_safe_local_test_db

DB = os.environ.get("WEBSITE_TEST_DATABASE_URL", "")
pytestmark = pytest.mark.skipif(
    not is_safe_local_test_db(DB), reason="needs WEBSITE_TEST_DATABASE_URL (local migrated test database)"
)

NOW = datetime.now(timezone.utc).replace(microsecond=0)
DAY = timedelta(days=1)
INSURED = NOW + 400 * DAY


def _engine():
    return create_async_engine(DB, poolclass=NullPool)


SEED = """
INSERT INTO tenants (id, name, email) VALUES (9101, 'WEB A', 'a@web.test'), (9102, 'WEB B', 'b@web.test');
INSERT INTO clients (id, tenant_id, full_name, phone) VALUES (9101, 9101, 'Ann Client', '+254700000001');
INSERT INTO vehicles (id, tenant_id, make, model, year, plate_number, vin, status, daily_rate, body_type, seats,
                      insurance_expiry, show_on_website, is_archived, transmission) VALUES
 -- Agency A: two 7-seat Prados, one 5-seat Prado, one Note
 (9201, 9101, 'Toyota', 'Prado', 2016, 'KAA001A', 'VINSECRET1', 'available', 14000, 'suv', 7, :insured, true, false, 'automatic'),
 (9202, 9101, 'Toyota', 'Prado', 2019, 'KAA002A', NULL,        'available', 15000, 'suv', 7, :insured, true, false, 'automatic'),
 (9203, 9101, 'Toyota', 'Prado', 2018, 'KAA003A', NULL,        'available', 13000, 'suv', 5, :insured, true, false, NULL),
 (9204, 9101, 'Nissan', 'Note',  2015, 'KAA004A', NULL,        'maintenance', 3500, 'hatchback', 5, :insured, true, false, NULL),
 -- Agency A, hidden: insurance expired / switched off / no seats / archived / not activated
 (9205, 9101, 'Honda', 'Vezel', 2017, 'KAA005A', NULL, 'available', 6000, 'mid_suv', 5, :expired, true, false, NULL),
 (9206, 9101, 'Honda', 'Fit',   2017, 'KAA006A', NULL, 'available', 3000, 'hatchback', 5, :insured, false, false, NULL),
 (9207, 9101, 'Mazda', 'Demio', 2017, 'KAA007A', NULL, 'available', 3500, NULL, NULL, :insured, true, false, NULL),
 (9208, 9101, 'Mazda', 'CX5',   2017, 'KAA008A', NULL, 'available', 8000, 'suv', 5, :insured, true, true, NULL),
 (9209, 9101, 'Mazda', 'Axela', 2017, 'KAA009A', NULL, 'pending_activation', 4000, 'sedan', 5, :insured, true, false, NULL),
 -- Agency B
 (9301, 9102, 'Subaru', 'Forester', 2018, 'KBB001B', NULL, 'available', 9000, 'suv', 5, :insured, true, false, NULL);
INSERT INTO vehicle_photos (id, tenant_id, vehicle_id, url, position) VALUES
 (9401, 9101, 9202, 'https://api.test/api/v1/files/tenant_9101/vehicle/a.jpg', 0),
 (9402, 9101, 9205, 'https://api.test/api/v1/files/tenant_9101/vehicle/b.jpg', 0),
 (9403, 9102, 9301, 'https://api.test/api/v1/files/tenant_9102/vehicle/c.jpg', 0);
-- Prado 9201 is booked days 10-14 from now; a cancelled booking on 9202 must not count.
INSERT INTO bookings (id, tenant_id, client_id, vehicle_id, booking_number, currency_code, start_date, end_date,
                      pickup_at, scheduled_return_at, status, total_amount, is_archived) VALUES
 (9501, 9101, 9101, 9201, 'WB1', 'KES', :b1s, :b1e, :b1s, :b1e, 'confirmed', 1, false),
 (9502, 9101, 9101, 9202, 'WB2', 'KES', :b1s, :b1e, :b1s, :b1e, 'cancelled', 1, false);
"""

CLEAN = """
DELETE FROM website_enquiries WHERE tenant_id IN (9101, 9102);
DELETE FROM website_keys WHERE tenant_id IN (9101, 9102);
DELETE FROM bookings WHERE tenant_id IN (9101, 9102);
DELETE FROM vehicle_photos WHERE tenant_id IN (9101, 9102);
DELETE FROM vehicles WHERE tenant_id IN (9101, 9102);
DELETE FROM clients WHERE tenant_id IN (9101, 9102);
DELETE FROM tenants WHERE id IN (9101, 9102);
"""

KEY_A = "rgw_test_key_for_agency_a_0000000000000000000"
KEY_B = "rgw_test_key_for_agency_b_0000000000000000000"
KEY_OLD = "rgw_test_key_revoked_000000000000000000000000"


async def _system(sql, **params):
    engine = _engine()
    async with engine.begin() as conn:
        await conn.execute(text("SELECT set_config('app.is_system', 'true', true)"))
        for statement in [s for s in sql.split(";\n") if s.strip()]:
            used = {k: v for k, v in params.items() if f":{k}" in statement}
            await conn.execute(text(statement), used)
    await engine.dispose()


@pytest.fixture
def site(monkeypatch):
    import asyncio

    import app.models  # noqa: F401  (register every table, as the app does)
    import app.models.airport_transfer  # noqa: F401  (not exported by app.models)
    import app.models.document_registry  # noqa: F401
    from app.core.limiter import limiter
    from app.db.database import RlsAsyncSession, get_db
    from app.website import router as site_router
    from app.website.keys import hash_key

    async def setup():
        await _system(CLEAN)
        await _system(
            SEED, insured=INSURED, expired=NOW - DAY, b1s=NOW + 10 * DAY, b1e=NOW + 14 * DAY,
        )
        await _system(
            "INSERT INTO website_keys (tenant_id, key_hash, key_prefix, revoked_at) VALUES "
            "(9101, :a, 'rgw_a', NULL), (9102, :b, 'rgw_b', NULL), (9101, :o, 'rgw_o', now())",
            a=hash_key(KEY_A), b=hash_key(KEY_B), o=hash_key(KEY_OLD),
        )

    asyncio.run(setup())

    engine = _engine()
    maker = async_sessionmaker(engine, class_=RlsAsyncSession, expire_on_commit=False, autoflush=False)

    async def real_db():
        async with maker() as session:
            yield session

    sent = []

    async def no_notify(*args):
        sent.append(args)

    monkeypatch.setattr(site_router, "_notify_staff_bg", no_notify)
    app = FastAPI()
    app.state.limiter = limiter
    app.include_router(site_router.router)
    app.dependency_overrides[get_db] = real_db
    was = limiter.enabled
    limiter.enabled = False
    client = TestClient(app, raise_server_exceptions=True)
    client.sent = sent
    yield client
    limiter.enabled = was
    asyncio.run(_system(CLEAN))
    asyncio.run(engine.dispose())


def _get(client, path, key=KEY_A, **params):
    return client.get(path, headers={"X-Site-Key": key}, params=params)


def test_fleet_shows_only_this_agencys_listed_cars_grouped(site):
    res = _get(site, "/site/fleet")
    assert res.status_code == 200, res.text
    body = res.json()
    keys = {g["key"]: g for g in body["groups"]}
    assert set(keys) == {"toyota-prado-7-seats", "toyota-prado-5-seats", "nissan-note-5-seats"}
    assert body["total_cars"] == 4
    prado7 = keys["toyota-prado-7-seats"]
    assert (prado7["units"], prado7["daily_rate_from"], prado7["year_from"], prado7["year_to"]) == (2, 14000, 2016, 2019)
    assert prado7["photo_ids"] == [9401]
    raw = res.text
    for secret in ("KAA001A", "VINSECRET1", "9101", "9201", "Forester", "Vezel", "Fit", "Demio"):
        assert secret not in raw


def test_other_agencys_key_sees_only_its_own(site):
    body = _get(site, "/site/fleet", key=KEY_B).json()
    assert [g["key"] for g in body["groups"]] == ["subaru-forester-5-seats"]


def test_revoked_and_unknown_keys_are_refused(site):
    assert _get(site, "/site/fleet", key=KEY_OLD).status_code == 401
    assert _get(site, "/site/fleet", key="rgw_unknown_key_xxxxxxxxxxxxxxxxxxxxxxx").status_code == 401


def test_availability_counts_bookings_and_maintenance(site):
    def avail(start_days, end_days):
        res = _get(
            site, "/site/availability",
            pickup_at=(NOW + start_days * DAY).isoformat(), return_at=(NOW + end_days * DAY).isoformat(),
        )
        assert res.status_code == 200, res.text
        return {g["key"]: g for g in res.json()["groups"]}

    clear = avail(2, 5)
    assert (clear["toyota-prado-7-seats"]["available"], clear["toyota-prado-7-seats"]["state"]) == (2, "available")
    assert clear["toyota-prado-7-seats"]["total"] == 14000 * 3
    assert clear["nissan-note-5-seats"]["state"] == "fully_booked"  # in the garage
    clash = avail(11, 13)
    prado7 = clash["toyota-prado-7-seats"]
    assert (prado7["available"], prado7["state"]) == (1, "last_one")  # 9201 booked, the cancelled one doesn't count
    assert prado7["daily_rate"] == 15000  # the cheaper one is taken


def test_fully_booked_group_says_when_it_is_free_again(site):
    import asyncio

    asyncio.run(_system(
        "INSERT INTO bookings (id, tenant_id, client_id, vehicle_id, booking_number, currency_code, start_date, end_date, "
        "pickup_at, scheduled_return_at, status, total_amount, is_archived) VALUES "
        "(9503, 9101, 9101, 9203, 'WB3', 'KES', :s, :e, :s, :e, 'active', 1, false)",
        s=NOW + 1 * DAY, e=NOW + 6 * DAY,
    ))
    res = _get(site, "/site/availability", pickup_at=(NOW + 2 * DAY).isoformat(), return_at=(NOW + 4 * DAY).isoformat())
    prado5 = {g["key"]: g for g in res.json()["groups"]}["toyota-prado-5-seats"]
    assert prado5["state"] == "fully_booked"
    assert datetime.fromisoformat(prado5["next_free_at"]) == NOW + 6 * DAY


def test_bad_dates_are_refused(site):
    r = _get(site, "/site/availability", pickup_at=(NOW + 3 * DAY).isoformat(), return_at=(NOW + 2 * DAY).isoformat())
    assert r.status_code == 400
    r = _get(site, "/site/availability", pickup_at=(NOW - 3 * DAY).isoformat(), return_at=(NOW + 2 * DAY).isoformat())
    assert r.status_code == 400


def test_photos_only_of_listed_cars_of_this_agency(site, monkeypatch):
    from app.services import storage

    class Fake:
        def signed_url(self, relative, ttl_seconds=600):
            return f"https://cdn.test/{relative}?sig=1"

    monkeypatch.setattr(storage, "get_backend", lambda: Fake())
    ok = site.get("/site/photos/9401", headers={"X-Site-Key": KEY_A}, follow_redirects=False)
    assert ok.status_code == 302 and ok.headers["location"].startswith("https://cdn.test/tenant_9101/vehicle/a.jpg")
    assert _get(site, "/site/photos/9402").status_code == 404  # its car's insurance expired
    assert _get(site, "/site/photos/9403").status_code == 404  # another agency's photo
    other = site.get("/site/photos/9403", headers={"X-Site-Key": KEY_B}, follow_redirects=False)
    assert other.status_code == 302 and "tenant_9102" in other.headers["location"]


def test_request_is_saved_for_this_agency_only_and_holds_no_car(site):
    import asyncio

    payload = {
        "service": "self_drive", "group_key": "toyota-prado-7-seats", "pickup_place": "Utawala office",
        "pickup_at": (NOW + 2 * DAY).isoformat(), "return_at": (NOW + 5 * DAY).isoformat(),
        "full_name": "jane  wanjiru", "phone": "0712 345 678", "customer_ip": "41.90.1.2",
    }
    res = site.post("/site/enquiries", json=payload, headers={"X-Site-Key": KEY_A})
    assert res.status_code == 201, res.text
    assert res.json() == {"received": True}
    assert len(site.sent) == 1

    async def read_as(tenant):
        engine = _engine()
        async with engine.begin() as conn:
            await conn.execute(text("SELECT set_config('app.tenant_id', :t, true)"), {"t": str(tenant)})
            rows = (await conn.execute(text("SELECT tenant_id, car_label, ip_hash, full_name, phone FROM website_enquiries"))).all()
            bookings = (await conn.execute(text("SELECT count(*) FROM bookings WHERE vehicle_id IN (9201, 9202) AND status <> 'cancelled'"))).scalar()
        await engine.dispose()
        return rows, bookings

    rows_a, bookings = asyncio.run(read_as(9101))
    assert [(r[0], r[1]) for r in rows_a] == [(9101, "Toyota Prado · 7 seats")]
    assert rows_a[0][2] and "41.90" not in rows_a[0][2]
    assert (rows_a[0][3], rows_a[0][4]) == ("Jane Wanjiru", "+254712345678")  # tidied like everywhere else
    assert bookings == 1  # only the seeded one: a request never books a car
    rows_b, _ = asyncio.run(read_as(9102))
    assert rows_b == []

    # Five an hour per customer, then a polite no.
    for _ in range(4):
        assert site.post("/site/enquiries", json=payload, headers={"X-Site-Key": KEY_A}).status_code == 201
    assert site.post("/site/enquiries", json=payload, headers={"X-Site-Key": KEY_A}).status_code == 429
