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

from datetime import datetime
from typing import Optional

from app.core.login_codes import CODE_TTL, REMEMBER_DEVICE_FOR, LoginCodes, mask_email, new_code

__all__ = [
    "CODE_TTL", "REMEMBER_DEVICE_FOR", "mask_email", "new_code", "issue_challenge", "read_challenge",
    "challenge_still_valid", "code_matches", "issue_device_token", "device_is_remembered",
]
from app.partners.models import Partner
from app.partners.security import as_utc

_codes = LoginCodes("partner")
CHALLENGE_TYPE = _codes.challenge_type
DEVICE_TYPE = _codes.device_type


def _password_stamp(partner: Partner) -> int:
    return int(as_utc(partner.password_changed_at).timestamp()) if partner.password_changed_at else 0


def issue_challenge(partner: Partner, code: str, now: datetime) -> str:
    return _codes.issue_challenge(partner.id, partner.tenant_id, partner.email, _password_stamp(partner), code, now)


def read_challenge(token: str) -> Optional[tuple[int, int, dict]]:
    """(partner_id, tenant_id, claims), or None if forged, expired or not a challenge."""
    read = _codes.read_challenge(token)
    if read is None or read[1] is None:
        return None
    return read  # type: ignore[return-value]


def challenge_still_valid(partner: Partner, claims: dict) -> bool:
    """Same email and password as when it was issued, and not used by a sign-in since."""
    return _codes.challenge_still_valid(claims, partner.email, _password_stamp(partner), partner.last_login_at)


def code_matches(partner: Partner, claims: dict, code: str) -> bool:
    return _codes.code_matches(claims, partner.id, code)


def issue_device_token(partner: Partner, now: datetime) -> str:
    return _codes.issue_device_token(partner.id, partner.email, _password_stamp(partner), now)


def device_is_remembered(partner: Partner, token: Optional[str]) -> bool:
    return _codes.device_is_remembered(token, partner.id, partner.email, _password_stamp(partner))
