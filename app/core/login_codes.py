"""Emailed sign-in codes, shared by every kind of account.

After the right password, the person types a 6-digit code emailed to them,
unless this device is remembered (app/services/remembered_devices.py).

Nothing here is stored in the database:

* The *challenge* is a signed 10-minute token naming the account and carrying
  an HMAC of the code (never the code itself, and not a plain hash, which could
  be brute-forced from the token). It only works while the account keeps the
  same email and password ("stamp"), and only until the account next signs in,
  so each code works once.
* Remembered devices are database rows: app/services/remembered_devices.py.

Each kind of account (partner, staff) uses its own token types, so a token
issued for one can never be used for the other.
"""
from __future__ import annotations

import hashlib
import hmac
import secrets
from datetime import datetime, timedelta, timezone
from typing import Optional

import jwt

from app.core.config import get_settings
from app.core.security import ALGORITHM

settings = get_settings()

CODE_TTL = timedelta(minutes=10)


def _ms(moment: datetime) -> int:
    value = moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)
    return int(value.timestamp() * 1000)


def _code_mac(kind: str, account_id: int, issued_ms: int, code: str) -> str:
    message = f"{kind}:{account_id}:{issued_ms}:{code}".encode()
    return hmac.new(settings.SECRET_KEY.encode(), message, hashlib.sha256).hexdigest()


def _decode(token: str, token_type: str) -> Optional[dict]:
    try:
        claims = jwt.decode(
            token, settings.SECRET_KEY, algorithms=[ALGORITHM], options={"require": ["exp", "sub", "type"]}
        )
    except Exception:
        return None
    return claims if claims.get("type") == token_type else None


def new_code() -> str:
    return f"{secrets.randbelow(1_000_000):06d}"


def mask_email(email: str) -> str:
    """al***@example.com: enough to recognise, not enough to harvest."""
    name, _, domain = email.partition("@")
    return f"{name[:2]}***@{domain}"


def secret_stamp(value: Optional[str]) -> str:
    """A short keyed fingerprint of a secret (e.g. a password hash). Changes when it changes."""
    digest = hmac.new(settings.SECRET_KEY.encode(), (value or "").encode(), hashlib.sha256).hexdigest()
    return digest[:16]


class LoginCodes:
    """Sign-in challenges for one kind of account."""

    def __init__(self, kind: str):
        self.kind = kind
        self.challenge_type = f"{kind}_login_code"

    def issue_challenge(
        self, account_id: int, tenant_id: Optional[int], email: str, stamp, code: str, now: datetime
    ) -> str:
        issued_ms = _ms(now)
        payload = {
            "type": self.challenge_type,
            "sub": str(account_id),
            "tid": tenant_id,
            "email": email,
            "pwd": stamp,
            "ms": issued_ms,
            "mac": _code_mac(self.kind, account_id, issued_ms, code),
            "exp": int((now + CODE_TTL).timestamp()),
        }
        return jwt.encode(payload, settings.SECRET_KEY, algorithm=ALGORITHM)

    def read_challenge(self, token: str) -> Optional[tuple[int, Optional[int], dict]]:
        """(account_id, tenant_id, claims), or None if forged, expired or not this kind of challenge."""
        claims = _decode(token, self.challenge_type)
        if not claims:
            return None
        try:
            tid = claims.get("tid")
            return int(claims["sub"]), (int(tid) if tid is not None else None), claims
        except (KeyError, TypeError, ValueError):
            return None

    @staticmethod
    def challenge_still_valid(claims: dict, email: str, stamp, last_login_at: Optional[datetime]) -> bool:
        """Same email and password as when it was issued, and not used by a sign-in since."""
        if claims.get("email") != email or claims.get("pwd") != stamp:
            return False
        issued_ms = claims.get("ms")
        if not isinstance(issued_ms, int):
            return False
        return last_login_at is None or _ms(last_login_at) < issued_ms

    def code_matches(self, claims: dict, account_id: int, code: str) -> bool:
        expected = claims.get("mac")
        if not isinstance(expected, str) or not isinstance(claims.get("ms"), int):
            return False
        return hmac.compare_digest(_code_mac(self.kind, account_id, claims["ms"], code), expected)
