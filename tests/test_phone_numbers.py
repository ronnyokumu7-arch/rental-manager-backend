"""Phone numbers: one standard form (+254712345678) however they are typed.

Unit tests need nothing; the database tests need a THROWAWAY Postgres
(see tests/_realdb.py) and are skipped without one.
"""
import importlib.util
from pathlib import Path

import pytest
import pytest_asyncio
from fastapi import Request
from sqlalchemy import text

import app.main  # noqa: F401  (loads every model so mappers can be built)
from app.core.phone import normalize_phone, phone_search_fragment, phone_variants

from _realdb import fresh_database, requires_test_db

STANDARD = "+254712345678"

TYPED_WAYS = [
    "0712345678", "0712 345 678", "0712-345-678", "(0712) 345678", " 0712345678 ",
    "712345678", "712 345 678",
    "254712345678", "254 712 345 678", "2540712345678",
    "+254712345678", "+254 712 345 678", "+254-712-345-678", "+254 (0) 712 345 678",
    "00254712345678", "00 254 712 345 678",
]


# ── The rule ────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("typed", TYPED_WAYS)
def test_every_way_of_typing_a_kenyan_number_gives_the_standard_form(typed):
    assert normalize_phone(typed) == STANDARD


def test_new_01_numbers_work_too():
    assert normalize_phone("0110 123 456") == "+254110123456"
    assert normalize_phone("110123456") == "+254110123456"


def test_foreign_numbers_keep_their_country_code():
    assert normalize_phone("+44 20 7946 0958") == "+442079460958"
    assert normalize_phone("001 202 555 0143") == "+12025550143"


def test_nothing_typed_is_no_number():
    assert normalize_phone(None) is None
    assert normalize_phone("") is None
    assert normalize_phone("   ") is None


def test_text_without_digits_is_kept_as_typed():
    assert normalize_phone(" n/a ") == "n/a"


def test_short_codes_and_tills_are_left_as_digits():
    assert normalize_phone("522522") == "522522"


def test_variants_cover_the_old_spellings():
    assert set(phone_variants("0712 345 678")) == {"+254712345678", "0712345678", "254712345678"}
    assert phone_variants(None) == []


@pytest.mark.parametrize("term,digits", [
    ("0712 345", "712345"), ("+254 712", "254712"), ("712-345", "712345"),
    ("0712345678", "712345678"), ("2540712", "254712"), ("00254712", "254712"),
])
def test_phone_searches_become_digits_found_in_standard_numbers(term, digits):
    assert phone_search_fragment(term) == digits
    assert digits in STANDARD


@pytest.mark.parametrize("term", ["Amina", "KDA 123A", "12", "", None])
def test_other_searches_are_not_treated_as_numbers(term):
    assert phone_search_fragment(term) is None


# ── Every model stores the standard form ────────────────────────────────────

def test_models_store_the_standard_form_whatever_was_typed():
    from app.models.bookings import Booking
    from app.models.client_invite import ClientInvite
    from app.models.clients import Client
    from app.models.drivers import Driver
    from app.models.platform_settings import PlatformSettings
    from app.models.quotations import Quotation
    from app.models.tenant_profile import TenantProfile
    from app.models.tenants import Tenant
    from app.models.users import User
    from app.partners.models import Partner

    typed = "0712 345 678"
    objects = [
        (Client(phone=typed, driver_phone=typed, next_of_kin_phone=typed), ["phone", "driver_phone", "next_of_kin_phone"]),
        (Driver(phone=typed), ["phone"]),
        (User(phone_number=typed), ["phone_number"]),
        (Tenant(phone_number=typed, admin_phone=typed), ["phone_number", "admin_phone"]),
        (TenantProfile(phone=typed, mpesa_number=typed, airtel_number=typed), ["phone", "mpesa_number", "airtel_number"]),
        (ClientInvite(expected_phone=typed), ["expected_phone"]),
        (Quotation(client_phone=typed), ["client_phone"]),
        (Booking(client_driver_phone=typed), ["client_driver_phone"]),
        (PlatformSettings(platform_phone=typed), ["platform_phone"]),
        (Partner(phone_number=typed, mpesa_phone=typed), ["phone_number", "mpesa_phone"]),
    ]
    for obj, fields in objects:
        for field in fields:
            assert getattr(obj, field) == STANDARD, f"{type(obj).__name__}.{field}"

    later = Client(phone=STANDARD)
    later.phone = "254 798 765 432"
    assert later.phone == "+254798765432"
    later.next_of_kin_phone = ""
    assert later.next_of_kin_phone is None


# ── The migration for numbers already saved ─────────────────────────────────

def _migration():
    path = Path(__file__).resolve().parents[1] / "alembic/versions/a8c2e4f6b1d3_standard_phone_numbers.py"
    spec = importlib.util.spec_from_file_location("standard_phone_migration", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_migration_rule_matches_the_app_rule():
    migration = _migration()
    for typed in TYPED_WAYS + ["+44 20 7946 0958", "522522", "n/a", "", None, "0110 123 456"]:
        assert migration.standard_phone(typed) == normalize_phone(typed), typed


def test_migration_plan_keeps_duplicates_in_one_agency_and_allows_them_across_agencies():
    migration = _migration()
    rows = [
        (1, 7, "0712 345 678"),     # becomes standard
        (2, 7, "0712345678"),       # same person again in agency 7: left alone
        (3, 7, "+254700000001"),    # already standard: untouched
        (4, 8, "0712-345-678"),     # agency 8 may hold the same number
        (5, 7, "0799 000 111"),
    ]
    changes, kept = migration.plan_changes(rows, 50, unique=True)
    assert changes == [
        (1, "0712 345 678", STANDARD),
        (4, "0712-345-678", STANDARD),
        (5, "0799 000 111", "+254799000111"),
    ]
    assert kept == [(2, 7, "0712345678", STANDARD)]


def test_migration_plan_skips_numbers_that_would_not_fit():
    migration = _migration()
    changes, _ = migration.plan_changes([(1, None, "07123456789012345678")], 20, unique=False)
    assert changes == []


# ── Real database ───────────────────────────────────────────────────────────


@pytest_asyncio.fixture
async def engine_db():
    async with fresh_database(["tenants", "tenant_profiles", "clients", "drivers"]) as pair:
        yield pair


def _request():
    return Request({"type": "http", "method": "POST", "path": "/", "headers": [], "client": ("1.1.1.1", 1)})


async def _seed(session):
    from app.core.security import get_password_hash
    from app.models.clients import Client, ClientStatus
    from app.models.drivers import Driver
    from app.models.tenants import Tenant

    session.add_all([Tenant(id=1, name="Alpha", email="a@example.com"), Tenant(id=2, name="Beta", email="b@example.com")])
    await session.commit()
    password_hash = get_password_hash("correct-horse-1")
    for cid, tenant, phone, id_number in [
        (10, 1, "+254700000010", "10101010"), (11, 1, "+254700000011", "11111111"),
        (12, 1, "+254700000012", "12121212"), (20, 2, "+254700000020", "20202020"),
    ]:
        session.add(Client(
            id=cid, tenant_id=tenant, status=ClientStatus.active, first_name="A", last_name="B", full_name="A B",
            phone=phone, id_type="national_id", id_number=id_number, email=f"c{cid}@example.com",
            is_portal_user=True, password_hash=password_hash,
        ))
    session.add(Driver(id=30, tenant_id=1, full_name="D R", phone="+254700000030", id_number="30303030", dl_number="DL30"))
    await session.commit()


async def _old_spellings(session):
    """Write numbers the way they were saved before (the models would standardise them)."""
    await session.execute(text("SELECT set_config('app.is_system', 'true', false)"))
    for sql in [
        "UPDATE clients SET phone = '0712 345 678', next_of_kin_phone = '0722-000-111' WHERE id = 10",
        "UPDATE clients SET phone = '0712345678' WHERE id = 11",          # duplicate of 10 in agency 1
        "UPDATE clients SET phone = '+254 733 000 012', driver_phone = '733000099' WHERE id = 12",
        "UPDATE clients SET phone = '0712-345-678' WHERE id = 20",        # same number, other agency
        "UPDATE drivers SET phone = '0744 000 030' WHERE id = 30",
        "UPDATE tenants SET phone_number = '254 700 111 222', admin_phone = '0700111333' WHERE id = 1",
    ]:
        await session.execute(text(sql))
    await session.commit()


@pytest.mark.asyncio
@requires_test_db
async def test_migration_rewrites_saved_numbers_and_leaves_agency_duplicates(engine_db, monkeypatch):
    session, engine = engine_db
    await _seed(session)
    await _old_spellings(session)

    migration = _migration()
    monkeypatch.setattr(migration, "PHONE_COLUMNS", tuple(
        c for c in migration.PHONE_COLUMNS if c[0] in ("clients", "drivers", "tenants", "tenant_profiles")
    ))
    async with engine.begin() as conn:
        await conn.execute(text("SELECT set_config('app.is_system', 'true', true)"))
        await conn.run_sync(migration.standardise)

    async with engine.begin() as conn:
        await conn.execute(text("SELECT set_config('app.is_system', 'true', true)"))
        clients = {r.id: r for r in (await conn.execute(text(
            "SELECT id, phone, driver_phone, next_of_kin_phone FROM clients ORDER BY id"))).fetchall()}
        driver_phone = (await conn.execute(text("SELECT phone FROM drivers WHERE id = 30"))).scalar()
        tenant = (await conn.execute(text("SELECT phone_number, admin_phone FROM tenants WHERE id = 1"))).one()

    assert clients[10].phone == STANDARD and clients[10].next_of_kin_phone == "+254722000111"
    assert clients[11].phone == "0712345678"              # duplicate kept, not crashed
    assert clients[12].phone == "+254733000012" and clients[12].driver_phone == "+254733000099"
    assert clients[20].phone == STANDARD                   # other agency is fine
    assert driver_phone == "+254744000030"
    assert tuple(tenant) == ("+254700111222", "+254700111333")

    # Running it again changes nothing.
    async with engine.begin() as conn:
        await conn.execute(text("SELECT set_config('app.is_system', 'true', true)"))
        await conn.run_sync(migration.standardise)
        again = (await conn.execute(text("SELECT phone FROM clients WHERE id = 11"))).scalar()
    assert again == "0712345678"


@pytest.mark.asyncio
@requires_test_db
@pytest.mark.parametrize("typed", ["0712345678", "0712 345 678", "712345678", "+254 712 345 678", "254712345678"])
async def test_client_signs_in_however_the_number_is_typed(engine_db, typed):
    from app.models.clients import Client
    from app.routers import client_auth

    session, _ = engine_db
    await _seed(session)
    client = await session.get(Client, 10)
    client.phone = "0712 345 678"          # stored as +254712345678 by the model
    await session.commit()

    login = await client_auth.client_login.__wrapped__(
        request=_request(),
        payload=client_auth.ClientLoginRequest(tenant_id=1, login_identifier=typed, password="correct-horse-1"),
        db=session,
    )
    assert login.client.id == 10
    assert login.client.phone == STANDARD


@pytest.mark.asyncio
@requires_test_db
async def test_same_number_typed_differently_is_still_a_duplicate(engine_db):
    from app.services.client_identity import check_identity_conflicts

    session, _ = engine_db
    await _seed(session)
    await session.execute(text("SELECT set_config('app.is_system', 'true', false)"))
    conflicts = await check_identity_conflicts(session, 1, phone="0700 000 010")
    assert [c.field for c in conflicts] == ["phone"]


@pytest.mark.asyncio
@requires_test_db
async def test_driver_search_finds_standard_numbers_from_local_typing(engine_db):
    from sqlalchemy import or_, select

    from app.core.phone import phone_search_fragment
    from app.models.drivers import Driver

    session, _ = engine_db
    await _seed(session)
    await session.execute(text("SELECT set_config('app.is_system', 'true', false)"))
    for term in ("0700 000 030", "0700000030", "700000030", "+254700000030"):
        like = f"%{term}%"
        matches = [Driver.full_name.ilike(like), Driver.phone.ilike(like)]
        digits = phone_search_fragment(term)
        if digits:
            matches.append(Driver.phone.ilike(f"%{digits}%"))
        found = (await session.execute(select(Driver.id).where(or_(*matches)))).scalars().all()
        assert found == [30], term
