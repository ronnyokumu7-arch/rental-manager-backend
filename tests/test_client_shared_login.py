"""Shared client-portal login (email + password + emailed code), on a real database.

Covers: wrong email/password look the same, codes only after the right
password, agencies only where email AND password match, remembered devices
(30 days, dropped on password/email change), limits and expiry, one-use
passes, email change, email as the only way in (setup, forgot/reset), and the new
tables' access policy. Needs a THROWAWAY Postgres: see tests/_realdb.py.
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
    async with fresh_database(["tenants", "tenant_profiles", "clients", "client_login_codes", "client_trusted_devices"]) as (session, _engine):
        yield session


@pytest_asyncio.fixture
async def engine_db():
    async with fresh_database(["tenants", "tenant_profiles", "clients", "client_login_codes", "client_trusted_devices"]) as pair:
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


async def _start(db, email="amina@example.com", password=PASSWORD, device_token=None):
    """Returns (response, {email: code}) — the codes the route would email."""
    from app.routers import client_auth

    background = BackgroundTasks()
    response = await client_auth.start_shared_login.__wrapped__(
        request=_request(),
        payload=client_auth.LoginStartRequest(email=email, password=password, device_token=device_token),
        background=background, db=db,
    )
    sent = {task.args[0]: task.args[1] for task in background.tasks}
    return response, sent


async def _verify(db, challenge_id, code, remember=False):
    from app.routers import client_auth

    return await client_auth.verify_shared_login.__wrapped__(
        request=_request(),
        payload=client_auth.LoginVerifyRequest(challenge_id=challenge_id, code=code, remember_device=remember),
        db=db,
    )


async def _complete(db, ticket, tenant_id, device_token=None):
    from app.routers import client_auth

    return await client_auth.complete_shared_login.__wrapped__(
        request=_request(),
        payload=client_auth.LoginCompleteRequest(ticket=ticket, tenant_id=tenant_id, device_token=device_token),
        db=db,
    )


def _pass_hours(token: str) -> float:
    from app.core.security import decode_access_token

    payload = decode_access_token(token)
    return (payload["exp"] - payload["iat"]) / 3600


async def _code_login(db, email="amina@example.com", remember=False):
    start, sent = await _start(db, email)
    assert start.status == "code_sent"
    return await _verify(db, start.challenge_id, sent[email], remember)


def _wrong(code: str) -> str:
    return f"{(int(code) + 1) % 1_000_000:06d}"


# ── Step 1: email + password ────────────────────────────────────────────────

async def test_wrong_password_and_unknown_email_look_the_same_and_send_nothing(db):
    from app.core.errors import BadRequestError

    await _tenant(db, 1, "Alpha Rentals")
    await _client(db, client_id=10, tenant_id=1)

    messages = []
    for email, password in [("amina@example.com", "wrong"), ("nobody@example.com", PASSWORD)]:
        with pytest.raises(BadRequestError) as caught:
            await _start(db, email, password)
        messages.append(caught.value.detail)
    assert messages[0] == messages[1]


async def test_right_password_emails_one_code_to_that_address(db):
    await _tenant(db, 1, "Alpha Rentals")
    await _client(db, client_id=10, tenant_id=1)

    start, sent = await _start(db, "  Amina@Example.com ")
    assert start.status == "code_sent" and start.challenge_id
    assert list(sent) == ["amina@example.com"]


async def test_accounts_without_portal_or_password_cannot_sign_in(db):
    from app.core.errors import BadRequestError

    await _tenant(db, 1, "Alpha Rentals")
    await _client(db, client_id=11, tenant_id=1, email="no.portal@example.com", portal=False)
    await _client(db, client_id=12, tenant_id=1, phone="+254733000333", id_number="3",
                  email="no.password@example.com", password=False)

    for email in ("no.portal@example.com", "no.password@example.com"):
        with pytest.raises(BadRequestError):
            await _start(db, email)


async def test_five_wrong_passwords_pause_that_email(db):
    from app.core.errors import BadRequestError, RateLimitedError

    await _tenant(db, 1, "Alpha Rentals")
    await _client(db, client_id=10, tenant_id=1)
    for _ in range(5):
        with pytest.raises(BadRequestError):
            await _start(db, password="wrong")
    with pytest.raises(RateLimitedError):
        await _start(db)                       # even the right password waits


# ── Step 2/3: only agencies where email AND password match ──────────────────

async def test_same_email_and_password_at_two_agencies_lists_both(db):
    await _tenant(db, 1, "Beta Cars")
    await _tenant(db, 2, "Alpha Rentals")
    await _client(db, client_id=10, tenant_id=1)
    await _client(db, client_id=20, tenant_id=2)

    result = await _code_login(db)
    assert [(a.tenant_id, a.name) for a in result.agencies] == [(2, "ALPHA RENTALS"), (1, "BETA CARS")]  # names are saved in capitals


async def test_a_different_password_at_another_agency_keeps_it_hidden(db):
    from app.core.security import get_password_hash
    from app.models.clients import Client

    await _tenant(db, 1, "Alpha Rentals")
    await _tenant(db, 2, "Beta Cars")
    await _client(db, client_id=10, tenant_id=1)
    await _client(db, client_id=20, tenant_id=2)
    await db.execute(update(Client).where(Client.id == 20).values(password_hash=get_password_hash("other-pass-2")))
    await db.commit()

    result = await _code_login(db)
    assert [a.tenant_id for a in result.agencies] == [1]


async def test_code_then_chosen_agency_signs_in(db):
    await _tenant(db, 1, "Alpha Rentals")
    await _tenant(db, 2, "Beta Cars")
    await _client(db, client_id=10, tenant_id=1)
    await _client(db, client_id=20, tenant_id=2)

    verified = await _code_login(db)
    login = await _complete(db, verified.ticket, 2)
    assert login.client.id == 20 and login.client.tenant_id == 2
    assert login.access_token


async def test_pass_cannot_open_an_agency_that_was_not_listed(db):
    from app.core.errors import BadRequestError

    await _tenant(db, 1, "Alpha Rentals")
    await _tenant(db, 2, "Beta Cars")
    await _client(db, client_id=10, tenant_id=1)
    await _client(db, client_id=20, tenant_id=2, email="someone.else@example.com")

    verified = await _code_login(db)
    with pytest.raises(BadRequestError):
        await _complete(db, verified.ticket, 2)


async def test_pass_works_once(db):
    from app.core.errors import BadRequestError

    await _tenant(db, 1, "Alpha Rentals")
    await _client(db, client_id=10, tenant_id=1)
    verified = await _code_login(db)

    await _complete(db, verified.ticket, 1)
    with pytest.raises(BadRequestError, match="expired"):
        await _complete(db, verified.ticket, 1)


async def test_email_changed_after_the_code_closes_the_account(db):
    from app.core.errors import BadRequestError
    from app.models.clients import Client

    await _tenant(db, 1, "Alpha Rentals")
    await _client(db, client_id=10, tenant_id=1)
    verified = await _code_login(db)

    await db.execute(update(Client).where(Client.id == 10).values(email="new@example.com"))
    await db.commit()
    with pytest.raises(BadRequestError):
        await _complete(db, verified.ticket, 1)


# ── Remembered devices ──────────────────────────────────────────────────────

async def test_remembered_device_skips_the_code(db):
    await _tenant(db, 1, "Alpha Rentals")
    await _client(db, client_id=10, tenant_id=1)
    verified = await _code_login(db, remember=True)
    assert verified.device_token

    again, sent = await _start(db, device_token=verified.device_token)
    assert again.status == "ready" and sent == {}
    assert [a.tenant_id for a in again.agencies] == [1]
    login = await _complete(db, again.ticket, 1)
    assert login.client.id == 10


# ── How long the portal pass lasts ──────────────────────────────────────────

async def test_pass_lasts_12_hours_without_remember(db):
    await _tenant(db, 1, "Alpha Rentals")
    await _client(db, client_id=10, tenant_id=1)
    verified = await _code_login(db, remember=False)
    login = await _complete(db, verified.ticket, 1)
    assert _pass_hours(login.access_token) == 12


async def test_ticking_remember_gives_a_30_day_pass(db):
    await _tenant(db, 1, "Alpha Rentals")
    await _client(db, client_id=10, tenant_id=1)
    verified = await _code_login(db, remember=True)
    login = await _complete(db, verified.ticket, 1, verified.device_token)
    assert _pass_hours(login.access_token) == 30 * 24


async def test_remembered_device_signing_in_again_gets_30_days(db):
    await _tenant(db, 1, "Alpha Rentals")
    await _client(db, client_id=10, tenant_id=1)
    verified = await _code_login(db, remember=True)
    again, _ = await _start(db, device_token=verified.device_token)
    login = await _complete(db, again.ticket, 1, verified.device_token)
    assert _pass_hours(login.access_token) == 30 * 24


async def test_made_up_or_other_email_device_token_gets_12_hours(db):
    await _tenant(db, 1, "Alpha Rentals")
    await _client(db, client_id=10, tenant_id=1)
    await _client(db, client_id=11, tenant_id=1, email="other@example.com", phone="+254711000222", id_number="99")
    other = await _code_login(db, email="other@example.com", remember=True)

    verified = await _code_login(db, remember=False)
    login = await _complete(db, verified.ticket, 1, "made-up-token-0123456789")
    assert _pass_hours(login.access_token) == 12

    verified = await _code_login(db, remember=False)
    login = await _complete(db, verified.ticket, 1, other.device_token)
    assert _pass_hours(login.access_token) == 12


async def test_not_remembering_gives_no_device(db):
    await _tenant(db, 1, "Alpha Rentals")
    await _client(db, client_id=10, tenant_id=1)
    verified = await _code_login(db, remember=False)
    assert verified.device_token is None


async def test_remembered_device_still_needs_the_right_password(db):
    from app.core.errors import BadRequestError

    await _tenant(db, 1, "Alpha Rentals")
    await _client(db, client_id=10, tenant_id=1)
    verified = await _code_login(db, remember=True)
    with pytest.raises(BadRequestError):
        await _start(db, password="wrong", device_token=verified.device_token)


async def test_password_change_forgets_the_device(db):
    from app.core.security import get_password_hash
    from app.models.clients import Client

    await _tenant(db, 1, "Alpha Rentals")
    await _client(db, client_id=10, tenant_id=1)
    verified = await _code_login(db, remember=True)

    await db.execute(update(Client).where(Client.id == 10).values(password_hash=get_password_hash("new-pass-22")))
    await db.commit()
    again, sent = await _start(db, password="new-pass-22", device_token=verified.device_token)
    assert again.status == "code_sent" and list(sent) == ["amina@example.com"]


async def test_device_is_tied_to_its_email(db):
    await _tenant(db, 1, "Alpha Rentals")
    await _client(db, client_id=10, tenant_id=1)
    await _client(db, client_id=11, tenant_id=1, phone="+254722000222", id_number="2", email="other@example.com")
    verified = await _code_login(db, remember=True)

    again, sent = await _start(db, "other@example.com", device_token=verified.device_token)
    assert again.status == "code_sent" and list(sent) == ["other@example.com"]


async def test_expired_device_needs_a_code(db):
    from app.models.client_login_code import ClientTrustedDevice

    await _tenant(db, 1, "Alpha Rentals")
    await _client(db, client_id=10, tenant_id=1)
    verified = await _code_login(db, remember=True)
    await db.execute(update(ClientTrustedDevice).values(expires_at=ClientTrustedDevice.created_at - timedelta(seconds=1)))
    await db.commit()

    again, _ = await _start(db, device_token=verified.device_token)
    assert again.status == "code_sent"


# ── Codes: expiry, tries, replacement, limits ───────────────────────────────

async def test_code_is_single_use(db):
    from app.core.errors import BadRequestError

    await _tenant(db, 1, "Alpha Rentals")
    await _client(db, client_id=10, tenant_id=1)
    start, sent = await _start(db)
    await _verify(db, start.challenge_id, sent["amina@example.com"])
    with pytest.raises(BadRequestError):
        await _verify(db, start.challenge_id, sent["amina@example.com"])


async def test_five_wrong_codes_block_even_the_right_one(db):
    from app.core.errors import BadRequestError

    await _tenant(db, 1, "Alpha Rentals")
    await _client(db, client_id=10, tenant_id=1)
    start, sent = await _start(db)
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
    start, sent = await _start(db)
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
    first, first_sent = await _start(db)
    second, second_sent = await _start(db)

    with pytest.raises(BadRequestError):
        await _verify(db, first.challenge_id, first_sent["amina@example.com"])
    await _verify(db, second.challenge_id, second_sent["amina@example.com"])


async def test_send_limit_per_email(db):
    from app.core.errors import RateLimitedError

    await _tenant(db, 1, "Alpha Rentals")
    await _client(db, client_id=10, tenant_id=1)
    for _ in range(5):
        _, sent = await _start(db)
        assert len(sent) == 1
    with pytest.raises(RateLimitedError):
        await _start(db)


async def test_codes_passes_and_devices_are_not_stored_in_plain_text(db):
    from app.models.client_login_code import ClientLoginCode, ClientTrustedDevice

    await _tenant(db, 1, "Alpha Rentals")
    await _client(db, client_id=10, tenant_id=1)
    start, sent = await _start(db)
    code = sent["amina@example.com"]
    verified = await _verify(db, start.challenge_id, code, remember=True)

    row = (await db.execute(select(ClientLoginCode))).scalars().one()
    device = (await db.execute(select(ClientTrustedDevice))).scalars().one()
    stored = " ".join(str(v) for v in (row.code_hash, row.ticket_hash, device.token_hash, device.account_marker))
    assert code not in stored and verified.ticket not in stored and verified.device_token not in stored
    assert PASSWORD not in stored
    assert re.fullmatch(r"[0-9a-f]{64}", row.code_hash)


# ── Email is the only way in ────────────────────────────────────────────────

async def test_phone_or_id_sign_in_is_gone():
    from app.routers import client_auth

    paths = {(route.path, tuple(sorted(route.methods))) for route in client_auth.router.routes}
    assert ("/clients/login", ("POST",)) not in paths
    assert not hasattr(client_auth, "ClientLoginRequest")


async def _invite(db, client_id, token="setup-token-123", hours=48):
    from datetime import datetime, timezone
    from app.models.clients import Client

    client = await db.get(Client, client_id)
    client.verification_token = token
    client.verification_expires_at = datetime.now(timezone.utc) + timedelta(hours=hours)
    await db.commit()
    return token


async def _setup(db, client_id, token, password="New-pass-2027"):
    from app.routers import client_auth

    return await client_auth.setup_portal_account.__wrapped__(
        request=_request(),
        payload=client_auth.PortalSetupRequest(token=token, client_id=client_id, tenant_id=1, password=password),
        db=db,
    )


async def test_setup_sets_password_then_email_sign_in_needs_a_code(db):
    await _tenant(db, 1, "Alpha Rentals")
    await _client(db, client_id=10, tenant_id=1, portal=False, password=False)
    token = await _invite(db, 10)

    done = await _setup(db, 10, token)
    assert done.model_dump() == {"email": "amina@example.com", "tenant_id": 1}
    assert not hasattr(done, "access_token")  # no pass without the emailed code

    start, sent = await _start(db, password="New-pass-2027")
    assert start.status == "code_sent" and "amina@example.com" in sent
    verified = await _verify(db, start.challenge_id, sent["amina@example.com"])
    login = await _complete(db, verified.ticket, 1)
    assert login.client.id == 10


async def test_setup_link_works_once(db):
    from fastapi import HTTPException

    await _tenant(db, 1, "Alpha Rentals")
    await _client(db, client_id=10, tenant_id=1, portal=False, password=False)
    token = await _invite(db, 10)
    await _setup(db, 10, token)
    with pytest.raises(HTTPException) as again:
        await _setup(db, 10, token)
    assert again.value.status_code == 400


async def test_setup_needs_an_email_on_file(db):
    from fastapi import HTTPException

    await _tenant(db, 1, "Alpha Rentals")
    await _client(db, client_id=10, tenant_id=1, email=None, portal=False, password=False)
    token = await _invite(db, 10)
    with pytest.raises(HTTPException) as no_email:
        await _setup(db, 10, token)
    assert "email" in no_email.value.detail.lower()


async def test_setup_needs_a_strong_password():
    from pydantic import ValidationError
    from app.routers import client_auth

    with pytest.raises(ValidationError):
        client_auth.PortalSetupRequest(token="t", client_id=1, tenant_id=1, password="alllowercase")


async def _forgot(db, email="amina@example.com"):
    from app.routers import client_auth

    background = BackgroundTasks()
    reply = await client_auth.forgot_password.__wrapped__(
        request=_request(), payload=client_auth.ForgotPasswordRequest(email=email), background=background, db=db,
    )
    return reply, [task.args for task in background.tasks]


def _token_from(link):
    return re.search(r"token=([^&]+)", link).group(1)


async def test_forgot_password_same_reply_and_only_real_accounts_get_mail(db):
    await _tenant(db, 1, "Alpha Rentals")
    await _client(db, client_id=10, tenant_id=1)

    known, sent = await _forgot(db)
    unknown, none_sent = await _forgot(db, "nobody@example.com")
    assert known == unknown
    assert none_sent == []
    assert len(sent) == 1
    to, _name, agency, link = sent[0]
    assert to == "amina@example.com" and agency.name == "ALPHA RENTALS"
    assert agency.email == "agency1@example.com"  # the footer can say how to reach them
    assert "/client/reset-password?email=amina@example.com&token=" in link


async def test_reset_changes_password_once_and_signs_out_everywhere(db):
    from fastapi import HTTPException
    from app.models.clients import Client
    from app.routers import client_auth

    await _tenant(db, 1, "Alpha Rentals")
    await _client(db, client_id=10, tenant_id=1)
    _reply, sent = await _forgot(db)
    token = _token_from(sent[0][3])

    stored = (await db.get(Client, 10)).password_reset_token_hash
    assert stored and token not in stored  # only a hash is kept

    payload = client_auth.ResetPasswordRequest(email="amina@example.com", token=token, new_password="Fresh-pass-2027")
    await client_auth.reset_password.__wrapped__(request=_request(), payload=payload, db=db)
    client = await db.get(Client, 10)
    await db.refresh(client)
    assert client.sessions_valid_from is not None and client.password_reset_token_hash is None

    with pytest.raises(HTTPException):  # the link works once
        await client_auth.reset_password.__wrapped__(request=_request(), payload=payload, db=db)

    start, codes_sent = await _start(db, password="Fresh-pass-2027")
    assert start.status == "code_sent" and codes_sent


async def test_reset_refuses_wrong_or_expired_token(db):
    from datetime import datetime, timezone
    from fastapi import HTTPException
    from app.models.clients import Client
    from app.routers import client_auth

    await _tenant(db, 1, "Alpha Rentals")
    await _client(db, client_id=10, tenant_id=1)
    _reply, sent = await _forgot(db)
    token = _token_from(sent[0][3])

    wrong = client_auth.ResetPasswordRequest(email="amina@example.com", token="x" * 43, new_password="Fresh-pass-2027")
    with pytest.raises(HTTPException):
        await client_auth.reset_password.__wrapped__(request=_request(), payload=wrong, db=db)

    other_email = client_auth.ResetPasswordRequest(email="eve@example.com", token=token, new_password="Fresh-pass-2027")
    with pytest.raises(HTTPException):
        await client_auth.reset_password.__wrapped__(request=_request(), payload=other_email, db=db)

    client = await db.get(Client, 10)
    client.password_reset_expires_at = datetime.now(timezone.utc) - timedelta(minutes=1)
    await db.commit()
    late = client_auth.ResetPasswordRequest(email="amina@example.com", token=token, new_password="Fresh-pass-2027")
    with pytest.raises(HTTPException):
        await client_auth.reset_password.__wrapped__(request=_request(), payload=late, db=db)


async def test_agency_brand_shows_name_only(db):
    from app.routers import client_auth

    await _tenant(db, 1, "Alpha Rentals")
    brand = await client_auth.agency_login_brand.__wrapped__(request=_request(), tenant_id=1, db=db)
    assert brand.model_dump() == {"name": "ALPHA RENTALS", "logo_url": None}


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
    _, sent = await _start(db, "amina.new@example.com")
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

    # The check reads as a temporary database user it creates and removes. A test
    # login without the right to create users (rolsuper or rolcreaterole) can't do
    # that: skip with the reason instead of failing before anything is checked.
    async with engine.connect() as conn:
        can_make_users = (await conn.execute(text(
            "SELECT rolsuper OR rolcreaterole FROM pg_roles WHERE rolname = current_user"
        ))).scalar()
    if not can_make_users:
        pytest.skip("needs a test database login that can create users (superuser or CREATEROLE)")

    await _tenant(session, 1, "Alpha Rentals")
    await _client(session, client_id=10, tenant_id=1)
    await _code_login(session, remember=True)  # one login row and one device (no agency)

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
        for table, policy, access in (
            (migration.TABLE, "client_login_codes_access", migration.ACCESS),
            (migration.DEVICES, "client_trusted_devices_access", migration.DEVICES_ACCESS),
        ):
            await conn.execute(text(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY"))
            await conn.execute(text(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY"))
            await conn.execute(text(f"CREATE POLICY {policy} ON {table} USING {access} WITH CHECK {access}"))
        await conn.execute(text("DROP ROLE IF EXISTS login_codes_reader"))
        await conn.execute(text("CREATE ROLE login_codes_reader"))
        await conn.execute(text("GRANT USAGE ON SCHEMA public TO login_codes_reader"))
        await conn.execute(text(f"GRANT SELECT ON {migration.TABLE}, {migration.DEVICES} TO login_codes_reader"))

    async def visible(settings: str, table: str) -> int:
        async with engine.begin() as conn:
            await conn.execute(text("SET LOCAL ROLE login_codes_reader"))
            if settings:
                await conn.execute(text(settings))
            return (await conn.execute(text(f"SELECT count(*) FROM {table}"))).scalar()

    try:
        for table in (migration.TABLE, migration.DEVICES):
            assert await visible("", table) == 0                                   # public request
            assert await visible("SET LOCAL app.tenant_id = '1'", table) == 0      # agency or client session
            assert await visible("SET LOCAL app.is_system = 'true'", table) == 1   # the login service
    finally:
        async with engine.begin() as conn:
            await conn.execute(text(f"DROP POLICY IF EXISTS client_login_codes_access ON {migration.TABLE}"))
            await conn.execute(text(f"DROP POLICY IF EXISTS client_trusted_devices_access ON {migration.DEVICES}"))
            await conn.execute(text(f"REVOKE ALL ON {migration.TABLE}, {migration.DEVICES} FROM login_codes_reader"))
            await conn.execute(text("REVOKE ALL ON SCHEMA public FROM login_codes_reader"))
            await conn.execute(text("DROP ROLE IF EXISTS login_codes_reader"))
