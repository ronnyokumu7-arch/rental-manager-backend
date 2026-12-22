"""Partner sign-in codes and remembered devices.

After the right password, a partner must also type a 6-digit code emailed to
them, unless this device was remembered within the last 30 days.

Nothing here is stored in the database:

* The *challenge* is a signed 10-minute token naming the partner and carrying
  an HMAC of the code (never the code itself, and not a plain hash, which could
  be brute-forced from the token). It only works while the account keeps the
  same email and password, and only until the partner next signs in, so each
  code works once.
* The *device token* is a signed 30-day token bound to the partner's email and
  password. Changing either one forgets every remembered device.
"""
from __future__ import annotations

import hashlib
import hmac
import secrets
from datetime import datetime, timedelta
from typing import Optional

import jwt

from app.core.config import get_settings
from app.core.security import ALGORITHM
from app.partners.models import Partner
from app.partners.security import as_utc

settings = get_settings()

CHALLENGE_TYPE = "partner_login_code"
DEVICE_TYPE = "partner_trusted_device"
CODE_TTL = timedelta(minutes=10)
REMEMBER_DEVICE_FOR = timedelta(days=30)


def _password_stamp(partner: Partner) -> int:
    return int(as_utc(partner.password_changed_at).timestamp()) if partner.password_changed_at else 0


def _ms(moment: datetime) -> int:
    return int(as_utc(moment).timestamp() * 1000)


def _code_mac(partner_id: int, issued_ms: int, code: str) -> str:
    message = f"{partner_id}:{issued_ms}:{code}".encode()
    return hmac.new(settings.SECRET_KEY.encode(), message, hashlib.sha256).hexdigest()


def _decode(token: str, kind: str) -> Optional[dict]:
    try:
        claims = jwt.decode(
            token, settings.SECRET_KEY, algorithms=[ALGORITHM], options={"require": ["exp", "sub", "type"]}
        )
    except Exception:
        return None
    return claims if claims.get("type") == kind else None


def new_code() -> str:
    return f"{secrets.randbelow(1_000_000):06d}"


def mask_email(email: str) -> str:
    """al***@example.com: enough to recognise, not enough to harvest."""
    name, _, domain = email.partition("@")
    return f"{name[:2]}***@{domain}"


def issue_challenge(partner: Partner, code: str, now: datetime) -> str:
    issued_ms = _ms(now)
    payload = {
        "type": CHALLENGE_TYPE,
        "sub": str(partner.id),
        "tid": partner.tenant_id,
        "email": partner.email,
        "pwd": _password_stamp(partner),
        "ms": issued_ms,
        "mac": _code_mac(partner.id, issued_ms, code),
        "exp": int((now + CODE_TTL).timestamp()),
    }
    return jwt.encode(payload, settings.SECRET_KEY, algorithm=ALGORITHM)


def read_challenge(token: str) -> Optional[tuple[int, int, dict]]:
    """(partner_id, tenant_id, claims), or None if forged, expired or not a challenge."""
    claims = _decode(token, CHALLENGE_TYPE)
    if not claims:
        return None
    try:
        return int(claims["sub"]), int(claims["tid"]), claims
    except (KeyError, TypeError, ValueError):
        return None


def challenge_still_valid(partner: Partner, claims: dict) -> bool:
    """Same email and password as when it was issued, and not used by a sign-in since."""
    if claims.get("email") != partner.email or claims.get("pwd") != _password_stamp(partner):
        return False
    issued_ms = claims.get("ms")
    if not isinstance(issued_ms, int):
        return False
    return partner.last_login_at is None or _ms(partner.last_login_at) < issued_ms


def code_matches(partner: Partner, claims: dict, code: str) -> bool:
    expected = claims.get("mac")
    if not isinstance(expected, str):
        return False
    return hmac.compare_digest(_code_mac(partner.id, claims["ms"], code), expected)


def issue_device_token(partner: Partner, now: datetime) -> str:
    payload = {
        "type": DEVICE_TYPE,
        "sub": str(partner.id),
        "email": partner.email,
        "pwd": _password_stamp(partner),
        "iat": int(now.timestamp()),
        "exp": int((now + REMEMBER_DEVICE_FOR).timestamp()),
    }
    return jwt.encode(payload, settings.SECRET_KEY, algorithm=ALGORITHM)


def device_is_remembered(partner: Partner, token: Optional[str]) -> bool:
    if not token:
        return False
    claims = _decode(token, DEVICE_TYPE)
    return bool(
        claims
        and claims.get("sub") == str(partner.id)
        and claims.get("email") == partner.email
        and claims.get("pwd") == _password_stamp(partner)
    )
