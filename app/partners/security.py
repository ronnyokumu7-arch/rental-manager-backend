"""Partner authentication primitives: tokens, lockout, password rules.

Pure helpers with no database access, so every rule here is unit-testable.
"""
from __future__ import annotations

import hashlib
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Optional

from app.core.security import create_access_token
from app.core.session_keys import SID_CLAIM

PARTNER_SUB_TYPE = "partner"

# Lockout: after this many wrong passwords in a row the account is locked for
# LOCKOUT_DURATION. Applies per account, on top of the per-IP rate limit.
MAX_FAILED_LOGINS = 5
LOCKOUT_DURATION = timedelta(minutes=15)

INVITE_TTL = timedelta(days=7)
PASSWORD_RESET_TTL = timedelta(hours=1)

# Refresh cookie is scoped to the partner auth endpoints only.
REFRESH_COOKIE_NAME = "rm_partner_refresh"
REFRESH_COOKIE_PATH = "/api/v1/partner/auth"

# A refresh token revoked less than this long ago is treated as a parallel
# rotation race and rotated forward instead of logging the partner out.
ROTATION_GRACE = timedelta(seconds=60)


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def as_utc(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def hash_token(raw: str) -> str:
    """SHA-256 of an opaque token. Only hashes are ever stored."""
    return hashlib.sha256(raw.strip().encode()).hexdigest()


def new_opaque_token() -> tuple[str, str]:
    """Return (raw token for the user, hash for the database). 256 bits of entropy."""
    raw = secrets.token_urlsafe(32)
    return raw, hash_token(raw)


def tokens_match(raw: str, stored_hash: Optional[str]) -> bool:
    """Constant-time check of a presented token against a stored hash."""
    if not stored_hash or not raw:
        return False
    return secrets.compare_digest(hash_token(raw), stored_hash)


def issue_access_token(partner_id: int, partner_tenant_id: int, session_key: Optional[str] = None) -> str:
    """Short-lived access token that can only ever authenticate a partner.
    session_key ties it to its sign-in (see app/core/session_keys.py)."""
    claims = {
        "sub_type": PARTNER_SUB_TYPE,
        "partner_tenant_id": partner_tenant_id,
    }
    if session_key:
        claims[SID_CLAIM] = session_key
    return create_access_token(subject=str(partner_id), claims=claims)


def validate_password_strength(password: str) -> str:
    """Same rules as staff passwords: 8-128 chars, upper, lower and a digit."""
    if not 8 <= len(password) <= 128:
        raise ValueError("Password must be 8 to 128 characters long")
    if not any(c.isupper() for c in password):
        raise ValueError("Password must contain at least one uppercase letter")
    if not any(c.islower() for c in password):
        raise ValueError("Password must contain at least one lowercase letter")
    if not any(c.isdigit() for c in password):
        raise ValueError("Password must contain at least one digit")
    return password


@dataclass(frozen=True)
class LockoutState:
    failed_login_attempts: int
    account_locked_until: Optional[datetime]


def is_locked(locked_until: Optional[datetime], now: datetime) -> bool:
    return locked_until is not None and as_utc(locked_until) > now


def after_failed_login(state: LockoutState, now: datetime) -> LockoutState:
    """Count a wrong password; lock the account once the limit is reached."""
    attempts = state.failed_login_attempts + 1
    if attempts >= MAX_FAILED_LOGINS:
        return LockoutState(failed_login_attempts=0, account_locked_until=now + LOCKOUT_DURATION)
    return LockoutState(failed_login_attempts=attempts, account_locked_until=state.account_locked_until)


def after_successful_login() -> LockoutState:
    return LockoutState(failed_login_attempts=0, account_locked_until=None)


def token_issued_before_password_change(
    issued_at: Optional[int], password_changed_at: Optional[datetime]
) -> bool:
    """True if an access token predates the latest password change (so it must die)."""
    if password_changed_at is None:
        return False
    if issued_at is None:
        return True
    return issued_at < int(as_utc(password_changed_at).timestamp())
