"""Partner sign-in codes and "Remember me": pure rules, no database."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import ValidationError

import app.models.airport_transfer  # noqa: F401  (mapper registration quirk)
from app.core.errors import AuthenticationError
from app.dependencies.auth import _authenticate_client, _authenticate_user
from app.partners import login_codes as lc
from app.partners.dependencies import partner_claims
from app.partners.schemas import PartnerVerifyCodeRequest

NOW = datetime.now(timezone.utc)
PWD_AT = datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)


def _partner(**kw):
    base = dict(id=7, tenant_id=3, email="p@example.com", password_changed_at=PWD_AT, last_login_at=None)
    base.update(kw)
    return SimpleNamespace(**base)


def _bearer(token):
    return HTTPAuthorizationCredentials(scheme="Bearer", credentials=token)


class _NoDb:
    def __getattr__(self, name):
        raise AssertionError(f"database touched via {name!r}")


def test_code_is_six_digits():
    for _ in range(200):
        code = lc.new_code()
        assert len(code) == 6 and code.isdigit()


def test_challenge_holds_no_code():
    partner = _partner()
    token = lc.issue_challenge(partner, "123456", NOW)
    assert "123456" not in token
    _, _, claims = lc.read_challenge(token)
    assert "123456" not in str(claims)


def test_right_code_matches_wrong_code_does_not():
    partner = _partner()
    pid, tid, claims = lc.read_challenge(lc.issue_challenge(partner, "123456", NOW))
    assert (pid, tid) == (7, 3)
    assert lc.code_matches(partner, claims, "123456")
    assert not lc.code_matches(partner, claims, "123457")
    # The code is tied to this partner: the same challenge can't sign in someone else.
    assert not lc.code_matches(_partner(id=8), claims, "123456")


def test_challenge_dies_after_a_sign_in_or_account_change():
    partner = _partner()
    _, _, claims = lc.read_challenge(lc.issue_challenge(partner, "123456", NOW))
    assert lc.challenge_still_valid(partner, claims)
    assert not lc.challenge_still_valid(_partner(last_login_at=NOW + timedelta(milliseconds=1)), claims)
    assert lc.challenge_still_valid(_partner(last_login_at=NOW - timedelta(seconds=1)), claims)
    assert not lc.challenge_still_valid(_partner(email="new@example.com"), claims)
    assert not lc.challenge_still_valid(_partner(password_changed_at=NOW), claims)


def test_expired_forged_or_other_tokens_are_not_challenges():
    partner = _partner()
    assert lc.read_challenge(lc.issue_challenge(partner, "123456", NOW - lc.CODE_TTL - timedelta(seconds=5))) is None
    assert lc.read_challenge(lc.issue_device_token(partner, NOW)) is None
    assert lc.read_challenge("not-a-token") is None
    import jwt
    forged = jwt.encode({"type": lc.CHALLENGE_TYPE, "sub": "7", "tid": 3, "exp": 9999999999}, "wrong", algorithm="HS256")
    assert lc.read_challenge(forged) is None


def test_remembered_device_is_bound_to_partner_email_and_password():
    partner = _partner()
    token = lc.issue_device_token(partner, NOW)
    assert lc.device_is_remembered(partner, token)
    assert not lc.device_is_remembered(partner, None)
    assert not lc.device_is_remembered(_partner(id=8), token)
    assert not lc.device_is_remembered(_partner(email="new@example.com"), token)
    assert not lc.device_is_remembered(_partner(password_changed_at=NOW), token)
    old = lc.issue_device_token(partner, NOW - lc.REMEMBER_DEVICE_FOR - timedelta(seconds=5))
    assert not lc.device_is_remembered(partner, old)
    # A challenge is not a device token.
    assert not lc.device_is_remembered(partner, lc.issue_challenge(partner, "123456", NOW))


@pytest.mark.asyncio
async def test_new_tokens_never_sign_anyone_in():
    partner = _partner()
    for token in (lc.issue_challenge(partner, "123456", NOW), lc.issue_device_token(partner, NOW)):
        with pytest.raises(AuthenticationError):
            partner_claims(_bearer(token))
        with pytest.raises(AuthenticationError):
            await _authenticate_user(_bearer(token), _NoDb())
        with pytest.raises(AuthenticationError):
            await _authenticate_client(_bearer(token), _NoDb())


def test_mask_email():
    assert lc.mask_email("alice@example.com") == "al***@example.com"


@pytest.mark.parametrize("code,ok", [("123456", True), (" 123 456 ", True), ("12345", False), ("12345a", False), ("1234567", False)])
def test_verify_request_code_format(code, ok):
    if ok:
        assert PartnerVerifyCodeRequest(challenge="x" * 30, code=code).code == "123456"
    else:
        with pytest.raises(ValidationError):
            PartnerVerifyCodeRequest(challenge="x" * 30, code=code)


def test_verify_request_refuses_extra_fields():
    with pytest.raises(ValidationError):
        PartnerVerifyCodeRequest(challenge="x" * 30, code="123456", partner_id=1)
