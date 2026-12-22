"""Shared client-portal login with email codes, on a real database.

Covers: no leaks at any step, agencies appear only with matching identifier
AND proven email, limits and expiry, one-use passes, email change, the
agency-link login staying unchanged, and the new table's access policy.
Needs a THROWAWAY Postgres: see tests/_realdb.py.
"""
import re
from datetime import timedelta

import pytest
import pytest_asyncio
from fastapi import BackgroundTasks, Request
from sqlalchemy import select, text, update

from _realdb import fresh_database, requires_test_db

pytestmark = [pytest.mark.asyncio, requires_test_db]

PASSWORD = "correct-horse-1"


@pytest_asyncio.fixture
async def db():
    async with fresh_database(["tenants", "tenant_profiles", "clients", "client_login_codes"]) as (session, _engine):
        yield session


@pytest_asyncio.fixture
async def engine_db():
    async with fresh_database(["tenants", "tenant_profiles", "clients", "client_login_codes"]) as pair:
        yield pair


@pytest.fixture(autouse=True)
def no_cache(monkeypatch):
    from app.routers import client_portal

    async def nothing(*_args, **_kwargs):
        return None

    monkeypatch.setattr(client_portal, "invalidate_client_cache", nothing)


def _request(path="/"):
    return Request({"type": "http", "method": "POST", "path": path, "headers": [], "client": ("1.1.1.1", 1)})


async def _tenant(db, tenant_id, name):
    from app.models.tenants import Tenant

    db.add(Tenant(id=tenant_id, name=name, email=f"agency{tenant_id}@example.com"))
    await db.commit()


_PASSWORD_HASH = None


def _password_hash():
    global _PASSWORD_HASH
    if _PASSWORD_HASH is None:
        from app.core.security import get_password_hash

        _PASSWORD_HASH = get_password_hash(PASSWORD)
    return _PASSWORD_HASH


async def _client(db, *, client_id, tenant_id, phone="+254711000111", id_number="11223344",
                  email="amina@example.com", portal=True, password=True):
    from app.models.clients import Client, ClientStatus

    client = Client(
        id=client_id, tenant_id=tenant_id, status=ClientStatus.active,
        first_name="Amina", last_name="Otieno", full_name="Amina Otieno",
        phone=phone, id_type="national_id", id_number=id_number, email=email,
        is_portal_user=portal, password_hash=_password_hash() if password else None,
    )
    db.add(client)
    await db.commit()
    return client


async def _start(db, identifier):
    from app.routers import client_auth

    background = BackgroundTasks()
    response = await client_auth.start_shared_login.__wrapped__(
        request=_request(), payload=client_auth.LoginStartRequest(login_identifier=identifier),
        background=background, db=db,
    )
    sent = {task.args[0]: task.args[1] for task in background.tasks}  # email -> code
    return response, sent


async def _verify(db, challenge_id, code):
    from app.routers import client_auth

    return await client_auth.verify_shared_login.__wrapped__(
        request=_request(), payload=client_auth.LoginVerifyRequest(challenge_id=challenge_id, code=code), db=db,
    )


async def _complete(db, ticket, tenant_id, password=PASSWORD):
    from app.routers import client_auth

    return await client_auth.complete_shared_login.__wrapped__(
        request=_request(),
        payload=client_auth.LoginCompleteRequest(ticket=ticket, tenant_id=tenant_id, password=password),
        db=db,
    )


def _wrong(code: str) -> str:
    return f"{(int(code) + 1) % 1_000_000:06d}"


# ── Step 1: nothing leaks ───────────────────────────────────────────────────

async def test_unknown_and_known_numbers_get_the_same_answer(db):
    await _tenant(db, 1, "Alpha Rentals")
    await _client(db, client_id=10, tenant_id=1)

    known, sent_known = await _start(db, "+254711000111")
    unknown, sent_unknown = await _start(db, "+254799999999")

    assert known.message == unknown.message
    assert len(known.challenge_id) == len(unknown.challenge_id)
    assert list(sent_known) == ["amina@example.com"]
    assert sent_unknown == {}


async def test_accounts_without_email_password_or_portal_get_no_code(db):
    await _tenant(db, 1, "Alpha Rentals")
    await _client(db, client_id=10, tenant_id=1, email=None)
    await _client(db, client_id=11, tenant_id=1, phone="+254722000222", id_number="2",
                  email="no.portal@example.com", portal=False)
    await _client(db, client_id=12, tenant_id=1, phone="+254733000333", id_number="3",
                  email="no.password@example.com", password=False)

    for phone in ("+254711000111", "+254722000222", "+254733000333"):
        _, sent = await _start(db, phone)
        assert sent == {}


async def test_phone_formats_and_id_number_all_work(db):
    await _tenant(db, 1, "Alpha Rentals")
    await _client(db, client_id=10, tenant_id=1)

    for identifier in ("0711000111", "254711000111", "+254711000111", "11223344"):
        _, sent = await _start(db, identifier)
        assert list(sent) == ["amina@example.com"], identifier


# ── Step 2/3: only agencies with identifier AND proven email ────────────────

async def test_same_email_at_two_agencies_lists_both(db):
    await _tenant(db, 1, "Beta Cars")
    await _tenant(db, 2, "Alpha Rentals")
    await _client(db, client_id=10, tenant_id=1)
    await _client(db, client_id=20, tenant_id=2)

    start, sent = await _start(db, "0711000111")
    result = await _verify(db, start.challenge_id, sent["amina@example.com"])

    assert [(a.tenant_id, a.name) for a in result.agencies] == [(2, "Alpha Rentals"), (1, "Beta Cars")]


async def test_a_different_email_only_opens_its_own_agency(db):
    await _tenant(db, 1, "Alpha Rentals")
    await _tenant(db, 2, "Beta Cars")
    await _client(db, client_id=10, tenant_id=1, email="amina@example.com")
    await _client(db, client_id=20, tenant_id=2, email="someone.else@example.com")

    start, sent = await _start(db, "0711000111")
    assert sorted(sent) == ["amina@example.com", "someone.else@example.com"]

    result = await _verify(db, start.challenge_id, sent["someone.else@example.com"])
    assert [a.tenant_id for a in result.agencies] == [2]


async def test_email_on_another_persons_record_does_not_reveal_it(db):
    """Agency 2 holds a different person (other phone and ID) with Amina's email."""
    await _tenant(db, 1, "Alpha Rentals")
    await _tenant(db, 2, "Beta Cars")
    await _client(db, client_id=10, tenant_id=1)
    await _client(db, client_id=20, tenant_id=2, phone="+254755000555", id_number="99999999")

    start, sent = await _start(db, "0711000111")
    result = await _verify(db, start.challenge_id, sent["amina@example.com"])
    assert [a.tenant_id for a in result.agencies] == [1]


async def test_right_password_logs_in_to_the_chosen_agency(db):
    await _tenant(db, 1, "Alpha Rentals")
    await _tenant(db, 2, "Beta Cars")
    await _client(db, client_id=10, tenant_id=1)
    await _client(db, client_id=20, tenant_id=2)

    start, sent = await _start(db, "0711000111")
    verified = await _verify(db, start.challenge_id, sent["amina@example.com"])
    login = await _complete(db, verified.ticket, 2)

    assert login.client.id == 20 and login.client.tenant_id == 2
    assert login.access_token


async def test_pass_cannot_open_an_agency_that_was_not_listed(db):
    from app.core.errors import BadRequestError

    await _tenant(db, 1, "Alpha Rentals")
    await _tenant(db, 2, "Beta Cars")
    await _client(db, client_id=10, tenant_id=1)
    await _client(db, client_id=20, tenant_id=2, phone="+254755000555", id_number="99999999")

    start, sent = await _start(db, "0711000111")
    verified = await _verify(db, start.challenge_id, sent["amina@example.com"])
    with pytest.raises(BadRequestError):
        await _complete(db, verified.ticket, 2)


async def test_pass_works_once(db):
    from app.core.errors import BadRequestError

    await _tenant(db, 1, "Alpha Rentals")
    await _client(db, client_id=10, tenant_id=1)
    start, sent = await _start(db, "0711000111")
    verified = await _verify(db, start.challenge_id, sent["amina@example.com"])

    await _complete(db, verified.ticket, 1)
    with pytest.raises(BadRequestError, match="expired"):
        await _complete(db, verified.ticket, 1)


async def test_five_wrong_passwords_end_the_sign_in(db):
    from app.core.errors import BadRequestError

    await _tenant(db, 1, "Alpha Rentals")
    await _client(db, client_id=10, tenant_id=1)
    start, sent = await _start(db, "0711000111")
    verified = await _verify(db, start.challenge_id, sent["amina@example.com"])

    for _ in range(5):
        with pytest.raises(BadRequestError, match="password"):
            await _complete(db, verified.ticket, 1, password="wrong")
    with pytest.raises(BadRequestError, match="expired"):
        await _complete(db, verified.ticket, 1)


async def test_email_changed_after_the_code_closes_the_account(db):
    from app.core.errors import BadRequestError
    from app.models.clients import Client

    await _tenant(db, 1, "Alpha Rentals")
    await _client(db, client_id=10, tenant_id=1)
    start, sent = await _start(db, "0711000111")
    verified = await _verify(db, start.challenge_id, sent["amina@example.com"])

    await db.execute(update(Client).where(Client.id == 10).values(email="new@example.com"))
    await db.commit()
    with pytest.raises(BadRequestError):
        await _complete(db, verified.ticket, 1)


# ── Codes: expiry, tries, replacement, limits ───────────────────────────────

async def test_code_is_single_use(db):
    from app.core.errors import BadRequestError

    await _tenant(db, 1, "Alpha Rentals")
    await _client(db, client_id=10, tenant_id=1)
    start, sent = await _start(db, "0711000111")
    await _verify(db, start.challenge_id, sent["amina@example.com"])
    with pytest.raises(BadRequestError):
        await _verify(db, start.challenge_id, sent["amina@example.com"])


async def test_five_wrong_codes_block_even_the_right_one(db):
    from app.core.errors import BadRequestError

    await _tenant(db, 1, "Alpha Rentals")
    await _client(db, client_id=10, tenant_id=1)
    start, sent = await _start(db, "0711000111")
    code = sent["amina@example.com"]
    for _ in range(5):
        with pytest.raises(BadRequestError):
            await _verify(db, start.challenge_id, _wrong(code))
    with pytest.raises(BadRequestError):
        await _verify(db, start.challenge_id, code)


async def test_expired_code_is_refused(db):
    from app.core.errors import BadRequestError
    from app.models.client_login_code import ClientLoginCode

    await _tenant(db, 1, "Alpha Rentals")
    await _client(db, client_id=10, tenant_id=1)
    start, sent = await _start(db, "0711000111")
    await db.execute(
        update(ClientLoginCode).values(expires_at=ClientLoginCode.created_at - timedelta(seconds=1))
    )
    await db.commit()
    with pytest.raises(BadRequestError):
        await _verify(db, start.challenge_id, sent["amina@example.com"])


async def test_new_code_cancels_the_old_one(db):
    from app.core.errors import BadRequestError

    await _tenant(db, 1, "Alpha Rentals")
    await _client(db, client_id=10, tenant_id=1)
    first, first_sent = await _start(db, "0711000111")
    second, second_sent = await _start(db, "+254711000111")

    with pytest.raises(BadRequestError):
        await _verify(db, first.challenge_id, first_sent["amina@example.com"])
    await _verify(db, second.challenge_id, second_sent["amina@example.com"])


async def test_send_limit_stops_more_emails_but_answers_the_same(db):
    await _tenant(db, 1, "Alpha Rentals")
    await _client(db, client_id=10, tenant_id=1)
    answers = []
    for _ in range(4):
        response, sent = await _start(db, "0711000111")
        answers.append((response.message, len(sent)))

    assert [n for _, n in answers] == [1, 1, 1, 0]
    assert len({message for message, _ in answers}) == 1


async def test_codes_and_passes_are_not_stored_in_plain_text(db):
    from app.models.client_login_code import ClientLoginCode

    await _tenant(db, 1, "Alpha Rentals")
    await _client(db, client_id=10, tenant_id=1)
    start, sent = await _start(db, "0711000111")
    code = sent["amina@example.com"]
    verified = await _verify(db, start.challenge_id, code)

    row = (await db.execute(select(ClientLoginCode))).scalars().one()
    stored = " ".join(str(v) for v in (row.code_hash, row.ticket_hash, row.identifier_key))
    assert code not in stored and verified.ticket not in stored and "0711000111" not in stored
    assert re.fullmatch(r"[0-9a-f]{64}", row.code_hash)


# ── Agency link login is unchanged ──────────────────────────────────────────

async def test_agency_link_login_still_works_without_email(db):
    from app.routers import client_auth

    await _tenant(db, 1, "Alpha Rentals")
    await _client(db, client_id=10, tenant_id=1, email=None)

    login = await client_auth.client_login.__wrapped__(
        request=_request(),
        payload=client_auth.ClientLoginRequest(tenant_id=1, login_identifier="0711000111", password=PASSWORD),
        db=db,
    )
    assert login.client.id == 10


async def test_agency_brand_shows_name_only(db):
    from app.routers import client_auth

    await _tenant(db, 1, "Alpha Rentals")
    brand = await client_auth.agency_login_brand.__wrapped__(request=_request(), tenant_id=1, db=db)
    assert brand.model_dump() == {"name": "Alpha Rentals", "logo_url": None}


# ── Email change (logged-in client) ─────────────────────────────────────────

async def _send_email_code(db, client, email):
    from app.routers import client_portal

    background = BackgroundTasks()
    await client_portal.send_email_change_code.__wrapped__(
        request=_request(), payload=client_portal.EmailChangeStart(email=email),
        background=background, db=db, current_client=client,
    )
    return background.tasks[0].args[1]


async def _confirm_email(db, client, code):
    from app.routers import client_portal

    return await client_portal.confirm_email_change.__wrapped__(
        request=_request(), payload=client_portal.EmailChangeConfirm(code=code), db=db, current_client=client,
    )


async def test_profile_save_cannot_change_email_without_a_code(db):
    from app.core.errors import BadRequestError
    from app.routers import client_portal

    await _tenant(db, 1, "Alpha Rentals")
    client = await _client(db, client_id=10, tenant_id=1)

    with pytest.raises(BadRequestError):
        await client_portal.update_my_profile.__wrapped__(
            request=_request(), payload=client_portal.PortalProfileUpdate(email="new@example.com"),
            db=db, current_client=client,
        )
    same = await client_portal.update_my_profile.__wrapped__(
        request=_request(),
        payload=client_portal.PortalProfileUpdate(email="AMINA@example.com", work_address="Westlands"),
        db=db, current_client=client,
    )
    assert same.email == "amina@example.com" and same.work_address == "Westlands"


async def test_new_email_is_saved_only_after_its_code(db):
    from app.core.errors import BadRequestError

    await _tenant(db, 1, "Alpha Rentals")
    client = await _client(db, client_id=10, tenant_id=1, email=None)

    code = await _send_email_code(db, client, "Amina.New@example.com")
    assert client.email is None
    with pytest.raises(BadRequestError):
        await _confirm_email(db, client, _wrong(code))
    updated = await _confirm_email(db, client, code)

    assert updated.email == "amina.new@example.com"
    _, sent = await _start(db, "0711000111")
    assert list(sent) == ["amina.new@example.com"]


async def test_email_used_by_another_client_of_the_agency_is_refused(db):
    from app.core.errors import ConflictError

    await _tenant(db, 1, "Alpha Rentals")
    client = await _client(db, client_id=10, tenant_id=1, email=None)
    await _client(db, client_id=11, tenant_id=1, phone="+254722000222", id_number="2", email="taken@example.com")

    with pytest.raises(ConflictError):
        await _send_email_code(db, client, "Taken@example.com")


# ── Access policy on the new table ──────────────────────────────────────────

async def test_login_codes_are_hidden_from_agency_and_public_sessions(engine_db):
    """Applies the migration's policy and reads as an ordinary (non-superuser) login."""
    import importlib.util
    from pathlib import Path

    from sqlalchemy.ext.asyncio import create_async_engine

    from _realdb import TEST_DB

    session, engine = engine_db
    await _tenant(session, 1, "Alpha Rentals")
    await _client(session, client_id=10, tenant_id=1)
    await _start(session, "0711000111")  # one login row (no agency)

    path = next((Path(__file__).resolve().parents[1] / "alembic" / "versions").glob("e7a9c1d3f5b2_*.py"))
    spec = importlib.util.spec_from_file_location("migration_e7a9c1d3f5b2", path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)

    async with engine.begin() as conn:
        await conn.execute(text(
            "CREATE OR REPLACE FUNCTION app_is_system() RETURNS boolean LANGUAGE sql STABLE AS "
            "$$ SELECT current_setting('app.is_system', true) = 'true' $$"
        ))
        await conn.execute(text(
            "CREATE OR REPLACE FUNCTION app_current_tenant_id() RETURNS bigint LANGUAGE sql STABLE AS "
            "$$ SELECT NULLIF(current_setting('app.tenant_id', true), '')::bigint $$"
        ))
        await conn.execute(text(f"ALTER TABLE {migration.TABLE} ENABLE ROW LEVEL SECURITY"))
        await conn.execute(text(f"ALTER TABLE {migration.TABLE} FORCE ROW LEVEL SECURITY"))
        await conn.execute(text(
            f"CREATE POLICY client_login_codes_access ON {migration.TABLE} "
            f"USING {migration.ACCESS} WITH CHECK {migration.ACCESS}"
        ))
        await conn.execute(text("DROP ROLE IF EXISTS login_codes_reader"))
        await conn.execute(text("CREATE ROLE login_codes_reader"))
        await conn.execute(text("GRANT USAGE ON SCHEMA public TO login_codes_reader"))
        await conn.execute(text(f"GRANT SELECT ON {migration.TABLE} TO login_codes_reader"))

    async def visible(settings: str) -> int:
        async with engine.begin() as conn:
            await conn.execute(text("SET LOCAL ROLE login_codes_reader"))
            if settings:
                await conn.execute(text(settings))
            return (await conn.execute(text(f"SELECT count(*) FROM {migration.TABLE}"))).scalar()

    try:
        assert await visible("") == 0                                   # public request
        assert await visible("SET LOCAL app.tenant_id = '1'") == 0      # agency or client session
        assert await visible("SET LOCAL app.is_system = 'true'") == 1   # the login service
    finally:
        async with engine.begin() as conn:
            await conn.execute(text(f"DROP POLICY IF EXISTS client_login_codes_access ON {migration.TABLE}"))
            await conn.execute(text(f"REVOKE ALL ON {migration.TABLE} FROM login_codes_reader"))
            await conn.execute(text("REVOKE ALL ON SCHEMA public FROM login_codes_reader"))
            await conn.execute(text("DROP ROLE IF EXISTS login_codes_reader"))
