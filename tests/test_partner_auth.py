"""Partner authentication: token separation, lockout, password and invite rules.

The most important property tested here is that the three kinds of token
(staff, client, partner) can never stand in for one another.
"""
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import ValidationError

import app.models.airport_transfer  # noqa: F401  (mapper registration quirk)
from app.core.errors import AuthenticationError, AuthorizationError
from app.core.security import create_access_token
from app.dependencies.auth import _authenticate_client, _authenticate_user
from app.partners.dependencies import partner_claims
from app.partners.schemas import (
    PartnerChangePasswordRequest,
    PartnerLoginRequest,
    PartnerRefreshRequest,
    PartnerResetPasswordRequest,
    PartnerSetupRequest,
)
from app.partners.security import (
    LOCKOUT_DURATION,
    MAX_FAILED_LOGINS,
    LockoutState,
    after_failed_login,
    hash_token,
    is_locked,
    issue_access_token,
    new_opaque_token,
    token_issued_before_password_change,
    tokens_match,
)
from app.core.security import decode_access_token

NOW = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)
STRONG = "Str0ngPassword"


def _bearer(token: str) -> HTTPAuthorizationCredentials:
    return HTTPAuthorizationCredentials(scheme="Bearer", credentials=token)


class _NoDb:
    """Any database access fails the test: rejection must happen before queries."""

    def __getattr__(self, name):
        raise AssertionError(f"database touched via {name!r} before the token was rejected")


# ── Token separation ─────────────────────────────────────────────────────────

def test_partner_token_carries_partner_identity_only():
    payload = decode_access_token(issue_access_token(7, 3))
    assert payload["sub"] == "7"
    assert payload["sub_type"] == "partner"
    assert payload["partner_tenant_id"] == 3
    assert payload["type"] == "access"
    assert "tenant_id" not in payload


def test_partner_claims_accepts_partner_token():
    partner_id, tenant_id, iat = partner_claims(_bearer(issue_access_token(7, 3)))
    assert (partner_id, tenant_id) == (7, 3)
    assert isinstance(iat, int)


@pytest.mark.parametrize(
    "claims",
    [
        None,  # legacy staff token: no sub_type
        {"sub_type": "staff"},
        {"sub_type": "client", "tenant_id": 3},
        {"sub_type": "PARTNER", "partner_tenant_id": 3},
        {"sub_type": "investor", "partner_tenant_id": 3},
    ],
)
def test_partner_claims_rejects_every_non_partner_token(claims):
    with pytest.raises(AuthenticationError):
        partner_claims(_bearer(create_access_token(subject="7", claims=claims)))


def test_partner_claims_rejects_missing_or_bad_tenant_claim():
    for claims in ({"sub_type": "partner"}, {"sub_type": "partner", "partner_tenant_id": "abc"}):
        with pytest.raises(AuthenticationError):
            partner_claims(_bearer(create_access_token(subject="7", claims=claims)))


def test_partner_claims_rejects_garbage_and_missing_credentials():
    with pytest.raises(AuthenticationError):
        partner_claims(None)
    with pytest.raises(AuthenticationError):
        partner_claims(_bearer("not-a-jwt"))
    with pytest.raises(AuthenticationError):
        partner_claims(HTTPAuthorizationCredentials(scheme="Basic", credentials=issue_access_token(7, 3)))


@pytest.mark.asyncio
async def test_staff_auth_rejects_partner_token_before_touching_db():
    with pytest.raises(AuthenticationError):
        await _authenticate_user(_bearer(issue_access_token(7, 3)), _NoDb())


@pytest.mark.asyncio
@pytest.mark.parametrize("sub_type", ["client", "partner", "investor", "anything-new"])
async def test_staff_auth_is_an_allow_list(sub_type):
    token = create_access_token(subject="1", claims={"sub_type": sub_type})
    with pytest.raises(AuthenticationError):
        await _authenticate_user(_bearer(token), _NoDb())


@pytest.mark.asyncio
async def test_client_auth_rejects_partner_token_before_touching_db():
    with pytest.raises((AuthenticationError, AuthorizationError)):
        await _authenticate_client(_bearer(issue_access_token(7, 3)), _NoDb())


@pytest.mark.asyncio
@pytest.mark.parametrize("sub_type", ["client", "partner"])
async def test_system_super_admin_check_rejects_non_staff_tokens(sub_type):
    from app.routers.system import verify_system_access

    token = create_access_token(subject="1", claims={"sub_type": sub_type, "partner_tenant_id": 1})
    with pytest.raises(AuthorizationError):
        await verify_system_access(
            x_cron_secret=None, authorization=f"Bearer {token}", db=_NoDb()
        )


# ── Opaque tokens ────────────────────────────────────────────────────────────

def test_opaque_tokens_are_random_and_only_hash_is_stored():
    raw1, hash1 = new_opaque_token()
    raw2, hash2 = new_opaque_token()
    assert raw1 != raw2 and hash1 != hash2
    assert len(raw1) >= 43  # 256 bits, url-safe
    assert hash1 == hash_token(raw1) and raw1 not in hash1
    assert tokens_match(raw1, hash1)
    assert not tokens_match(raw2, hash1)
    assert not tokens_match("", hash1)
    assert not tokens_match(raw1, None)


def test_issued_refresh_token_fits_refresh_request_schema():
    raw, _ = new_opaque_token()
    assert PartnerRefreshRequest(refresh_token=raw).refresh_token == raw


# ── Lockout ──────────────────────────────────────────────────────────────────

def test_account_locks_after_max_failed_logins():
    state = LockoutState(0, None)
    for _ in range(MAX_FAILED_LOGINS - 1):
        state = after_failed_login(state, NOW)
        assert not is_locked(state.account_locked_until, NOW)
    state = after_failed_login(state, NOW)
    assert is_locked(state.account_locked_until, NOW)
    assert state.account_locked_until == NOW + LOCKOUT_DURATION
    assert state.failed_login_attempts == 0  # fresh count once the lock expires


def test_lock_expires():
    locked_until = NOW + LOCKOUT_DURATION
    assert is_locked(locked_until, NOW + LOCKOUT_DURATION - timedelta(seconds=1))
    assert not is_locked(locked_until, NOW + LOCKOUT_DURATION)
    assert not is_locked(None, NOW)


def test_naive_lock_timestamp_is_treated_as_utc():
    assert is_locked((NOW + timedelta(minutes=1)).replace(tzinfo=None), NOW)


# ── Password change kills old access tokens ──────────────────────────────────

def test_tokens_issued_before_password_change_are_rejected():
    changed = NOW
    assert token_issued_before_password_change(int(NOW.timestamp()) - 1, changed)
    assert not token_issued_before_password_change(int(NOW.timestamp()), changed)
    assert not token_issued_before_password_change(int(NOW.timestamp()) + 60, changed)
    assert not token_issued_before_password_change(int(NOW.timestamp()), None)
    assert token_issued_before_password_change(None, changed)


# ── Request schemas ──────────────────────────────────────────────────────────

def test_emails_are_normalised_to_lowercase():
    # The database requires lowercase emails and RLS looks accounts up by exact match.
    assert PartnerLoginRequest(email="  Jane.Doe@Example.COM ", password="x").email == "jane.doe@example.com"


@pytest.mark.parametrize("weak", ["short1A", "alllowercase1", "ALLUPPERCASE1", "NoDigitsHere", "A1" + "a" * 127])
def test_weak_passwords_are_refused_on_setup_and_reset(weak):
    token, _ = new_opaque_token()
    with pytest.raises(ValidationError):
        PartnerSetupRequest(email="p@example.com", token=token, password=weak)
    with pytest.raises(ValidationError):
        PartnerResetPasswordRequest(email="p@example.com", token=token, new_password=weak)


def test_strong_password_and_real_token_are_accepted():
    token, _ = new_opaque_token()
    req = PartnerSetupRequest(email="P@Example.com", token=token, password=STRONG)
    assert req.email == "p@example.com"


def test_short_tokens_are_refused():
    with pytest.raises(ValidationError):
        PartnerSetupRequest(email="p@example.com", token="abc", password=STRONG)


# ── Wiring ───────────────────────────────────────────────────────────────────

def test_partner_routes_are_mounted():
    from app.main import app

    paths = set(app.openapi()["paths"])
    for path in (
        "/api/v1/partner/auth/login",
        "/api/v1/partner/auth/refresh",
        "/api/v1/partner/auth/logout",
        "/api/v1/partner/auth/setup",
        "/api/v1/partner/auth/forgot-password",
        "/api/v1/partner/auth/reset-password",
        "/api/v1/partner/auth/change-password",
        "/api/v1/partner/auth/verify-code",
        "/api/v1/partner/me",
    ):
        assert path in paths, path


def test_change_password_requires_partner_sign_in():
    from app.main import app

    op = app.openapi()["paths"]["/api/v1/partner/auth/change-password"]["post"]
    assert op.get("security"), "change-password must require a bearer token"


@pytest.mark.parametrize("weak", ["short1A", "alllowercase1", "NoDigitsHere"])
def test_change_password_refuses_weak_new_password(weak):
    with pytest.raises(ValidationError):
        PartnerChangePasswordRequest(current_password="anything", new_password=weak)


def test_change_password_needs_current_password():
    with pytest.raises(ValidationError):
        PartnerChangePasswordRequest(current_password="", new_password=STRONG)
    assert PartnerChangePasswordRequest(current_password="old", new_password=STRONG).new_password == STRONG
