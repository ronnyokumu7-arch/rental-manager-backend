"""Agency (staff) sign-in: emailed code, Remember me, session lifetimes. Pure rules, no database."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import ValidationError

import app.models.airport_transfer  # noqa: F401  (mapper registration quirk)
from app.core.errors import AuthenticationError
from app.core.login_codes import secret_stamp
from app.dependencies.auth import _authenticate_client, _authenticate_user
from app.partners import login_codes as partner_codes
from app.partners.dependencies import partner_claims
from app.routers._auth import session as staff
from app.schemas.auth import LoginRequest, VerifyLoginCodeRequest

NOW = datetime.now(timezone.utc)


class _NoDb:
    def __getattr__(self, name):
        raise AssertionError(f"database touched via {name!r}")


def _bearer(token):
    return HTTPAuthorizationCredentials(scheme="Bearer", credentials=token)


def _record(created, expires):
    return SimpleNamespace(created_at=created, expires_at=expires)


def test_unticked_session_never_grows_past_twelve_hours():
    signed_in = NOW - timedelta(hours=3)
    record = _record(signed_in, signed_in + staff.SHORT_SESSION)
    assert staff._renewed_expiry(record, NOW) == signed_in + staff.SHORT_SESSION
    # Renewing a renewed one still keeps the original end time.
    renewed = _record(NOW, staff._renewed_expiry(record, NOW))
    assert staff._renewed_expiry(renewed, NOW + timedelta(hours=1)) == signed_in + staff.SHORT_SESSION


def test_remembered_session_slides_seven_days():
    record = _record(NOW - timedelta(days=3), NOW - timedelta(days=3) + staff.REMEMBERED_SESSION)
    assert staff._renewed_expiry(record, NOW) == NOW + timedelta(days=7)


def test_sessions_from_before_this_change_keep_their_seven_days():
    record = _record(NOW - timedelta(days=2), NOW + timedelta(days=5))
    assert staff._renewed_expiry(record, NOW) == NOW + timedelta(days=7)


def test_new_session_lengths():
    assert staff._session_expiry(False, NOW) == NOW + timedelta(hours=12)
    assert staff._session_expiry(True, NOW) == NOW + timedelta(days=7)


def test_password_stamp_changes_with_the_password():
    assert secret_stamp("$2b$10$aaa") != secret_stamp("$2b$10$bbb")
    assert secret_stamp("$2b$10$aaa") == secret_stamp("$2b$10$aaa")
    assert "aaa" not in secret_stamp("$2b$10$aaa")


def test_staff_and_partner_tokens_never_mix():
    stamp = secret_stamp("hash")
    staff_challenge = staff.STAFF_CODES.issue_challenge(7, 3, "p@example.com", stamp, "123456", NOW)
    staff_device = staff.STAFF_CODES.issue_device_token(7, "p@example.com", stamp, NOW)
    assert partner_codes.read_challenge(staff_challenge) is None
    partner = SimpleNamespace(id=7, tenant_id=3, email="p@example.com", password_changed_at=None, last_login_at=None)
    assert not partner_codes.device_is_remembered(partner, staff_device)
    partner_challenge = partner_codes.issue_challenge(partner, "123456", NOW)
    assert staff.STAFF_CODES.read_challenge(partner_challenge) is None
    assert not staff.STAFF_CODES.device_is_remembered(
        partner_codes.issue_device_token(partner, NOW), 7, "p@example.com", stamp
    )


def test_staff_code_rules():
    stamp = secret_stamp("hash")
    codes = staff.STAFF_CODES
    uid, tid, claims = codes.read_challenge(codes.issue_challenge(7, None, "a@example.com", stamp, "123456", NOW))
    assert (uid, tid) == (7, None)  # platform admins have no agency
    assert codes.code_matches(claims, 7, "123456")
    assert not codes.code_matches(claims, 7, "123457")
    assert not codes.code_matches(claims, 8, "123456")
    assert codes.challenge_still_valid(claims, "a@example.com", stamp, None)
    assert not codes.challenge_still_valid(claims, "a@example.com", secret_stamp("new"), None)
    assert not codes.challenge_still_valid(claims, "b@example.com", stamp, None)
    assert not codes.challenge_still_valid(claims, "a@example.com", stamp, NOW + timedelta(seconds=1))


@pytest.mark.asyncio
async def test_new_staff_tokens_never_sign_anyone_in():
    stamp = secret_stamp("hash")
    for token in (
        staff.STAFF_CODES.issue_challenge(7, 3, "a@example.com", stamp, "123456", NOW),
        staff.STAFF_CODES.issue_device_token(7, "a@example.com", stamp, NOW),
    ):
        with pytest.raises(AuthenticationError):
            await _authenticate_user(_bearer(token), _NoDb())
        with pytest.raises(AuthenticationError):
            await _authenticate_client(_bearer(token), _NoDb())
        with pytest.raises(AuthenticationError):
            partner_claims(_bearer(token))


def test_login_request_defaults_to_not_remembered():
    req = LoginRequest(email="A@Example.com", password="Password1")
    assert req.remember is False and req.device_token is None


def test_verify_request_rules():
    assert VerifyLoginCodeRequest(challenge="x" * 30, code=" 123 456 ").code == "123456"
    with pytest.raises(ValidationError):
        VerifyLoginCodeRequest(challenge="x" * 30, code="12345")
    with pytest.raises(ValidationError):
        VerifyLoginCodeRequest(challenge="x" * 30, code="123456", user_id=1)


def test_verify_route_is_mounted():
    from app.main import app

    assert "/api/v1/auth/verify-code" in app.openapi()["paths"]


@pytest.mark.parametrize(
    "ua,label",
    [
        ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120.0 Safari/537.36", "Chrome on Windows"),
        ("Mozilla/5.0 (Windows NT 10.0) AppleWebKit/537.36 Chrome/120.0 Safari/537.36 Edg/120.0", "Edge on Windows"),
        ("Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 Version/17.0 Mobile Safari/604.1", "Safari on iPhone"),
        ("Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 CriOS/120.0 Mobile Safari/604.1", "Chrome on iPhone"),
        ("Mozilla/5.0 (Linux; Android 14) AppleWebKit/537.36 Chrome/120.0 Mobile Safari/537.36", "Chrome on Android"),
        ("Mozilla/5.0 (Macintosh; Intel Mac OS X 14_0; rv:121.0) Gecko/20100101 Firefox/121.0", "Firefox on Mac"),
        (None, "Browser"),
        ("curl/8.0", "Browser"),
    ],
)
def test_device_names_people_recognise(ua, label):
    from app.services.user_devices import device_label

    assert device_label(ua) == label


def test_device_account_stamp_follows_email_and_password():
    from app.services.user_devices import account_stamp

    a = SimpleNamespace(email="a@example.com", password_hash="h1")
    assert account_stamp(a) == account_stamp(SimpleNamespace(email="A@Example.com", password_hash="h1"))
    assert account_stamp(a) != account_stamp(SimpleNamespace(email="b@example.com", password_hash="h1"))
    assert account_stamp(a) != account_stamp(SimpleNamespace(email="a@example.com", password_hash="h2"))


def test_devices_drop_after_seven_idle_days():
    from app.services.user_devices import DEVICE_IDLE_LIMIT, MAX_REMEMBERED_DEVICES

    assert DEVICE_IDLE_LIMIT == timedelta(days=7)
    assert MAX_REMEMBERED_DEVICES == 5


def test_device_routes_are_mounted():
    from app.main import app

    paths = app.openapi()["paths"]
    for path in ("/api/v1/auth/devices", "/api/v1/auth/devices/{device_id}", "/api/v1/auth/devices/users/{user_id}"):
        assert path in paths, path
