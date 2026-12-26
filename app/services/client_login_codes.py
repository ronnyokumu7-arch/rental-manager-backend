# app/services/client_login_codes.py
"""
✅ Client-portal sign-in with email + password + an emailed code, and email
confirmation for a logged-in client.

SIGN-IN (/client/login, with or without an agency in the link)
  1. start_login(email, password, device_token): the password is checked on
     every portal account with that email (several agencies may share one).
     Wrong → one plain "email or password is incorrect". Right → a code is
     emailed, unless this browser proved a code before and asked to be
     remembered (30 days, same email, same passwords): then it is let through.
  2. verify_login_code(challenge_id, code, remember_device): proving the code
     gives a short-lived login pass and the agencies whose account matched
     both email and password. Optionally a device token to skip the code next time.
  3. complete_login(ticket, tenant_id, device_token): opens the chosen agency's
     account; a remembered device gets a 30-day portal pass instead of 12 hours.

This is the only way into the client portal (like staff and partners): the
agency's own link (/client/login?tenant_id=…) opens this same email sign-in
with that agency picked. Sign-in by phone or ID number was removed.

EMAIL CHANGE (logged-in client)
  start_email_change / confirm_email_change: a new address is saved only after
  the client enters the code sent to it.

SECURITY
  * Codes, passes and device tokens are stored as HMAC-SHA256 keyed with the
    app secret, so a database copy can't be used to try codes offline.
  * Codes: 6 digits, 10 minutes, one use, 5 wrong tries. A new code cancels
    the earlier ones for that email.
  * A code is only ever sent after the right password, so nobody can fill a
    stranger's inbox. Sends per email address are limited too.
  * Wrong passwords at one email address are counted: after 5 in 15 minutes
    that email is paused for the rest of the window.
  * A remembered device stops working after 30 days, or when the password,
    the email or the set of accounts changes.
  * The only cross-agency queries are here, run as system, and return only
    agency id, name and logo.
"""
from __future__ import annotations

import hashlib
import hmac
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Optional

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.errors import BadRequestError, ConflictError, RateLimitedError
from app.core.security import get_password_hash, verify_password
from app.db.database import set_system_rls_context
from app.models.client_login_code import (
    EMAIL_CHANGE, LOGIN, LOGIN_FAILURE, ClientLoginCode, ClientTrustedDevice,
)
from app.models.clients import Client
from app.models.tenant_profile import TenantProfile
from app.models.tenants import Tenant

CODE_TTL_MINUTES = 10
TICKET_TTL_MINUTES = 10
DEVICE_TTL_DAYS = 30
MAX_CODE_ATTEMPTS = 5
SEND_WINDOW = timedelta(minutes=15)
MAX_SENDS_PER_EMAIL = 5
MAX_PASSWORD_FAILURES = 5
MAX_EMAIL_CHANGE_SENDS = 3


def invalid_code() -> BadRequestError:
    return BadRequestError(
        title="Code Not Accepted",
        message="That code is wrong or has expired. Check your latest email, or ask for a new code.",
    )


def sign_in_expired() -> BadRequestError:
    return BadRequestError(
        title="Sign-In Expired",
        message="This sign-in has expired. Please start again.",
    )


def invalid_credentials() -> BadRequestError:
    return BadRequestError(
        title="Sign-In Failed",
        message="That email or password is not right. Try again, or use Forgot password.",
    )


def too_many_attempts() -> RateLimitedError:
    return RateLimitedError(
        title="Too Many Attempts",
        message="Too many wrong attempts. Sign-in for this email is paused for 15 minutes, or use Forgot password.",
    )


_dummy_hash: Optional[str] = None


def _dummy_password_hash() -> str:
    global _dummy_hash
    if _dummy_hash is None:
        _dummy_hash = get_password_hash("dummy-password-for-timing-only")
    return _dummy_hash


# ── Small helpers ───────────────────────────────────────────────────────────

def _now() -> datetime:
    return datetime.now(timezone.utc)


def keyed_hash(kind: str, value: str) -> str:
    secret = get_settings().SECRET_KEY.encode()
    return hmac.new(secret, f"{kind}:{value}".encode(), hashlib.sha256).hexdigest()


def _new_code() -> str:
    return f"{secrets.randbelow(1_000_000):06d}"


def _code_hash(challenge_id: str, code: str) -> str:
    return keyed_hash("code", f"{challenge_id}:{code.strip()}")


def normalize_email_address(email: str) -> str:
    return (email or "").strip().lower()


def _portal_ready():
    """A client record that can actually sign in to the portal."""
    return (
        Client.is_portal_user.is_(True),
        Client.password_hash.isnot(None),
        Client.is_archived.is_(False),
    )


def _account_marker(email: str, accounts) -> str:
    """Changes when the accounts or any of their passwords change."""
    parts = ",".join(f"{c.id}:{c.password_hash}" for c in sorted(accounts, key=lambda c: c.id))
    return keyed_hash("accounts", f"{email}|{parts}")


@dataclass
class CodeToSend:
    email: str
    code: str


@dataclass
class AgencyChoice:
    tenant_id: int
    name: str
    logo_url: Optional[str]


@dataclass
class LoginStart:
    """Either a code was emailed (challenge_id + code_to_send), or this device
    is remembered and the client goes straight on (ticket + agencies)."""
    challenge_id: Optional[str] = None
    code_to_send: Optional[CodeToSend] = None
    ticket: Optional[str] = None
    agencies: Optional[list[AgencyChoice]] = None


# ── Shared login ────────────────────────────────────────────────────────────

async def portal_accounts_for_email(db: AsyncSession, email: str):
    """Every portal account (any agency) that signs in with this email. Caller sets system RLS."""
    return await _accounts_for(db, normalize_email_address(email))


async def _accounts_for(db: AsyncSession, email: str, client_ids=None):
    stmt = select(Client).where(func.lower(Client.email) == email, *_portal_ready())
    if client_ids is not None:
        stmt = stmt.where(Client.id.in_(client_ids))
    return (await db.execute(stmt)).scalars().all()


async def _agency_choices(db: AsyncSession, tenant_ids: set[int]) -> list[AgencyChoice]:
    if not tenant_ids:
        return []
    rows = (await db.execute(
        select(Tenant.id, Tenant.name, TenantProfile.logo_url)
        .outerjoin(TenantProfile, TenantProfile.tenant_id == Tenant.id)
        .where(Tenant.id.in_(tenant_ids))
    )).all()
    return sorted(
        (AgencyChoice(tenant_id=t_id, name=name, logo_url=logo) for t_id, name, logo in rows),
        key=lambda a: a.name.lower(),
    )


def _issue_ticket(row: ClientLoginCode, now: datetime) -> str:
    ticket = secrets.token_urlsafe(32)
    row.ticket_hash = keyed_hash("ticket", ticket)
    row.ticket_expires_at = now + timedelta(minutes=TICKET_TTL_MINUTES)
    return ticket


async def _remembered_device(db: AsyncSession, token: Optional[str], email: str, marker: str, now: datetime):
    if not token:
        return None
    device = (await db.execute(
        select(ClientTrustedDevice).where(
            ClientTrustedDevice.token_hash == keyed_hash("device", token),
            ClientTrustedDevice.expires_at > now,
        )
    )).scalars().first()
    if device is None or device.email != email or not hmac.compare_digest(device.account_marker, marker):
        return None
    return device


async def start_login(
    db: AsyncSession, email: str, password: str, device_token: Optional[str] = None,
) -> LoginStart:
    """Raises invalid_credentials / too_many_attempts; otherwise a LoginStart."""
    await set_system_rls_context(db)
    now = _now()
    address = normalize_email_address(email)

    failures = await db.scalar(
        select(func.count()).select_from(ClientLoginCode).where(
            ClientLoginCode.purpose == LOGIN_FAILURE,
            ClientLoginCode.email == address,
            ClientLoginCode.created_at > now - SEND_WINDOW,
        )
    )
    if (failures or 0) >= MAX_PASSWORD_FAILURES:
        verify_password(password, _dummy_password_hash())
        raise too_many_attempts()

    candidates = await _accounts_for(db, address)
    if not candidates:
        verify_password(password, _dummy_password_hash())
    matched = [c for c in candidates if verify_password(password, c.password_hash)]
    if not matched:
        db.add(ClientLoginCode(
            purpose=LOGIN_FAILURE, challenge_id=secrets.token_urlsafe(32), email=address,
            code_hash=keyed_hash("failure", secrets.token_urlsafe(16)), expires_at=now,
            consumed_at=now,
        ))
        await db.commit()
        raise invalid_credentials()

    client_ids = sorted(c.id for c in matched)
    challenge_id = secrets.token_urlsafe(32)

    device = await _remembered_device(db, device_token, address, _account_marker(address, matched), now)
    if device is not None:
        device.last_used_at = now
        row = ClientLoginCode(
            purpose=LOGIN, challenge_id=challenge_id, client_ids=client_ids, email=address,
            code_hash=keyed_hash("device-login", secrets.token_urlsafe(16)),
            expires_at=now, consumed_at=now,
        )
        ticket = _issue_ticket(row, now)
        db.add(row)
        agencies = await _agency_choices(db, {c.tenant_id for c in matched})
        await db.commit()
        return LoginStart(ticket=ticket, agencies=agencies)

    sent = await db.scalar(
        select(func.count()).select_from(ClientLoginCode).where(
            ClientLoginCode.purpose == LOGIN,
            ClientLoginCode.email == address,
            ClientLoginCode.created_at > now - SEND_WINDOW,
        )
    )
    if (sent or 0) >= MAX_SENDS_PER_EMAIL:
        raise RateLimitedError(
            title="Too Many Codes",
            message="We've sent several codes already. Use the latest one, or wait 15 minutes and try again.",
        )

    # A new code cancels the earlier ones for this email.
    await db.execute(
        update(ClientLoginCode)
        .where(
            ClientLoginCode.purpose == LOGIN,
            ClientLoginCode.email == address,
            ClientLoginCode.consumed_at.is_(None),
        )
        .values(consumed_at=now)
    )
    code = _new_code()
    db.add(ClientLoginCode(
        purpose=LOGIN, challenge_id=challenge_id, client_ids=client_ids, email=address,
        code_hash=_code_hash(challenge_id, code),
        expires_at=now + timedelta(minutes=CODE_TTL_MINUTES),
    ))
    await db.commit()
    return LoginStart(challenge_id=challenge_id, code_to_send=CodeToSend(email=address, code=code))


async def verify_login_code(
    db: AsyncSession, challenge_id: str, code: str, remember_device: bool = False,
) -> tuple[str, list[AgencyChoice], Optional[str]]:
    """Returns (login pass, agencies, device token or None). Raises invalid_code."""
    await set_system_rls_context(db)
    now = _now()
    row = (await db.execute(
        select(ClientLoginCode)
        .where(
            ClientLoginCode.purpose == LOGIN,
            ClientLoginCode.challenge_id == challenge_id,
            ClientLoginCode.consumed_at.is_(None),
            ClientLoginCode.expires_at > now,
        )
        .with_for_update()
    )).scalars().first()

    if row is None or row.attempts >= MAX_CODE_ATTEMPTS:
        raise invalid_code()
    if not hmac.compare_digest(row.code_hash, _code_hash(challenge_id, code)):
        row.attempts += 1
        await db.commit()
        raise invalid_code()

    accounts = await _accounts_for(db, row.email, row.client_ids or [])
    agencies = await _agency_choices(db, {c.tenant_id for c in accounts})
    ticket = _issue_ticket(row, now)
    row.consumed_at = now

    device_token = None
    if remember_device and accounts:
        device_token = secrets.token_urlsafe(32)
        db.add(ClientTrustedDevice(
            token_hash=keyed_hash("device", device_token),
            email=row.email,
            account_marker=_account_marker(row.email, accounts),
            expires_at=now + timedelta(days=DEVICE_TTL_DAYS),
        ))
    await db.commit()
    return ticket, agencies, device_token


async def complete_login(
    db: AsyncSession, ticket: str, tenant_id: int, device_token: Optional[str] = None,
) -> tuple[Client, bool]:
    """Opens the chosen agency's account with the pass. Returns the client and
    whether this browser is a remembered device (a valid device token for these
    same accounts and passwords); the caller applies the usual account-state
    checks and issues the token."""
    await set_system_rls_context(db)
    now = _now()
    row = (await db.execute(
        select(ClientLoginCode)
        .where(
            ClientLoginCode.purpose == LOGIN,
            ClientLoginCode.ticket_hash == keyed_hash("ticket", ticket),
            ClientLoginCode.ticket_expires_at > now,
        )
        .with_for_update()
    )).scalars().first()
    if row is None:
        raise sign_in_expired()

    all_accounts = await _accounts_for(db, row.email, row.client_ids or [])
    accounts = [c for c in all_accounts if c.tenant_id == tenant_id]
    if not accounts:
        raise sign_in_expired()

    row.ticket_expires_at = now  # one use
    device = await _remembered_device(db, device_token, row.email, _account_marker(row.email, all_accounts), now)
    return accounts[0], device is not None


# ── Email change (logged-in client) ─────────────────────────────────────────

def _email_challenge_id(client: Client) -> str:
    return f"email-change:{client.id}"


async def start_email_change(db: AsyncSession, client: Client, new_email: str) -> CodeToSend:
    """Runs in the client's own agency context. Raises on limits or conflicts."""
    now = _now()
    address = new_email.strip().lower()
    if address == (client.email or "").strip().lower():
        raise BadRequestError(title="Same Email", message="This is already your email address.")

    taken = await db.scalar(
        select(func.count()).select_from(Client).where(
            Client.tenant_id == client.tenant_id,
            func.lower(Client.email) == address,
            Client.id != client.id,
        )
    )
    if taken:
        raise ConflictError(
            title="Email Unavailable",
            message="This email can't be used. Try a different one, or contact your agency.",
        )

    recent = await db.scalar(
        select(func.count()).select_from(ClientLoginCode).where(
            ClientLoginCode.purpose == EMAIL_CHANGE,
            ClientLoginCode.client_id == client.id,
            ClientLoginCode.created_at > now - SEND_WINDOW,
        )
    )
    if (recent or 0) >= MAX_EMAIL_CHANGE_SENDS:
        raise RateLimitedError(
            title="Too Many Codes",
            message="We've sent several codes already. Please wait 15 minutes and try again.",
        )

    await db.execute(
        update(ClientLoginCode)
        .where(
            ClientLoginCode.purpose == EMAIL_CHANGE,
            ClientLoginCode.client_id == client.id,
            ClientLoginCode.consumed_at.is_(None),
        )
        .values(consumed_at=now)
    )
    code = _new_code()
    challenge_id = _email_challenge_id(client)
    db.add(ClientLoginCode(
        purpose=EMAIL_CHANGE,
        challenge_id=challenge_id,
        tenant_id=client.tenant_id,
        client_id=client.id,
        email=address,
        code_hash=_code_hash(challenge_id, code),
        expires_at=now + timedelta(minutes=CODE_TTL_MINUTES),
    ))
    await db.commit()
    return CodeToSend(email=address, code=code)


async def confirm_email_change(db: AsyncSession, client: Client, code: str) -> str:
    """Returns the confirmed address. The caller saves it on the client."""
    now = _now()
    challenge_id = _email_challenge_id(client)
    row = (await db.execute(
        select(ClientLoginCode)
        .where(
            ClientLoginCode.purpose == EMAIL_CHANGE,
            ClientLoginCode.client_id == client.id,
            ClientLoginCode.tenant_id == client.tenant_id,
            ClientLoginCode.consumed_at.is_(None),
            ClientLoginCode.expires_at > now,
        )
        .order_by(ClientLoginCode.id.desc())
        .with_for_update()
    )).scalars().first()

    if row is None or row.attempts >= MAX_CODE_ATTEMPTS:
        raise invalid_code()
    if not hmac.compare_digest(row.code_hash, _code_hash(challenge_id, code)):
        row.attempts += 1
        await db.commit()
        raise invalid_code()

    row.consumed_at = now
    return row.email
