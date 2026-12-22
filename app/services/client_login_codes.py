# app/services/client_login_codes.py
"""
✅ Shared client-portal login and email confirmation with one-time email codes.

SHARED LOGIN (/client/login, no agency in the link)
  1. start_login(identifier): email a code to every address on the person's
     portal accounts (phone or ID match, portal enabled, has a password and an
     email). The caller always answers the same way, whether or not anything
     matched, and sends the emails after responding.
  2. verify_login_code(challenge_id, code): proving one address gives a
     short-lived login pass and the agencies whose record has BOTH the typed
     identifier AND that address. Nothing about other agencies is revealed.
  3. complete_login(ticket, tenant_id, password): the chosen agency's password.

EMAIL CHANGE (logged-in client)
  start_email_change / confirm_email_change: a new address is saved only after
  the client enters the code sent to it.

SECURITY
  * Codes and passes are stored as HMAC-SHA256 keyed with the app secret, so a
    database copy can't be used to try all 1,000,000 codes offline.
  * Codes: 6 digits, 10 minutes, one use, 5 wrong tries. A new login code
    cancels the earlier ones for that identifier.
  * Login pass: 10 minutes, one use, 5 wrong passwords.
  * Send limits per identifier and per address stop the button being used to
    flood someone's inbox. Hitting a limit looks exactly like success.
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

from sqlalchemy import func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.errors import BadRequestError, ConflictError, RateLimitedError
from app.core.security import get_password_hash, verify_password
from app.db.database import set_system_rls_context
from app.models.client_login_code import EMAIL_CHANGE, LOGIN, ClientLoginCode
from app.models.clients import Client
from app.models.tenant_profile import TenantProfile
from app.models.tenants import Tenant
from app.services.client_identity import _phone_variants, normalize_phone

CODE_TTL_MINUTES = 10
TICKET_TTL_MINUTES = 10
MAX_CODE_ATTEMPTS = 5
MAX_PASSWORD_ATTEMPTS = 5
SEND_WINDOW = timedelta(minutes=15)
MAX_SENDS_PER_IDENTIFIER = 3
MAX_SENDS_PER_EMAIL = 5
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


def invalid_password() -> BadRequestError:
    return BadRequestError(
        title="Sign-In Failed",
        message="That password is not right for this agency. Try again, or use the login link your agency sent you.",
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


def _identifier_terms(identifier: str) -> tuple[set[str], str, str]:
    """Phone variants, ID number form, and the keyed identifier for limits."""
    raw = identifier.strip()
    phones = set(_phone_variants(raw)) | {raw}
    id_number = raw.upper()
    # Same key whichever phone format was typed (07…, +254…, 254…).
    canonical = normalize_phone(raw) or id_number
    return phones, id_number, keyed_hash("identifier", canonical)


def _portal_ready():
    """A client record that can actually sign in to the portal."""
    return (
        Client.is_portal_user.is_(True),
        Client.password_hash.isnot(None),
        Client.is_archived.is_(False),
    )


@dataclass
class CodeToSend:
    email: str
    code: str


@dataclass
class AgencyChoice:
    tenant_id: int
    name: str
    logo_url: Optional[str]


# ── Shared login ────────────────────────────────────────────────────────────

async def start_login(db: AsyncSession, identifier: str) -> tuple[str, list[CodeToSend]]:
    """
    Returns (challenge_id, codes to email). challenge_id is always returned,
    even when nothing matched, so the answer never tells anything apart.
    """
    await set_system_rls_context(db)
    now = _now()
    challenge_id = secrets.token_urlsafe(32)
    phones, id_number, identifier_key = _identifier_terms(identifier)

    recent_challenges = await db.scalar(
        select(func.count(func.distinct(ClientLoginCode.challenge_id))).where(
            ClientLoginCode.purpose == LOGIN,
            ClientLoginCode.identifier_key == identifier_key,
            ClientLoginCode.created_at > now - SEND_WINDOW,
        )
    )
    if (recent_challenges or 0) >= MAX_SENDS_PER_IDENTIFIER:
        return challenge_id, []

    # A new code cancels the earlier ones for this identifier.
    await db.execute(
        update(ClientLoginCode)
        .where(
            ClientLoginCode.purpose == LOGIN,
            ClientLoginCode.identifier_key == identifier_key,
            ClientLoginCode.consumed_at.is_(None),
        )
        .values(consumed_at=now)
    )

    accounts = (await db.execute(
        select(Client.id, Client.email).where(
            or_(Client.phone.in_(phones), Client.id_number == id_number),
            Client.email.isnot(None),
            *_portal_ready(),
        )
    )).all()

    by_email: dict[str, list[int]] = {}
    for client_id, email in accounts:
        address = (email or "").strip().lower()
        if address:
            by_email.setdefault(address, []).append(client_id)

    to_send: list[CodeToSend] = []
    for address, client_ids in sorted(by_email.items()):
        sent_to_address = await db.scalar(
            select(func.count()).select_from(ClientLoginCode).where(
                ClientLoginCode.email == address,
                ClientLoginCode.created_at > now - SEND_WINDOW,
            )
        )
        if (sent_to_address or 0) >= MAX_SENDS_PER_EMAIL:
            continue
        code = _new_code()
        db.add(ClientLoginCode(
            purpose=LOGIN,
            challenge_id=challenge_id,
            identifier_key=identifier_key,
            client_ids=sorted(client_ids),
            email=address,
            code_hash=_code_hash(challenge_id, code),
            expires_at=now + timedelta(minutes=CODE_TTL_MINUTES),
        ))
        to_send.append(CodeToSend(email=address, code=code))

    await db.commit()
    return challenge_id, to_send


async def _login_accounts(db: AsyncSession, row: ClientLoginCode, tenant_id: Optional[int] = None):
    """Accounts this proven address may open: still portal-ready, still this address."""
    stmt = select(Client).where(
        Client.id.in_(row.client_ids or []),
        func.lower(Client.email) == row.email,
        *_portal_ready(),
    )
    if tenant_id is not None:
        stmt = stmt.where(Client.tenant_id == tenant_id)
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


async def verify_login_code(db: AsyncSession, challenge_id: str, code: str) -> tuple[str, list[AgencyChoice]]:
    """Returns (login pass, agencies). Raises INVALID_CODE for anything wrong."""
    await set_system_rls_context(db)
    now = _now()
    rows = (await db.execute(
        select(ClientLoginCode)
        .where(
            ClientLoginCode.purpose == LOGIN,
            ClientLoginCode.challenge_id == challenge_id,
            ClientLoginCode.consumed_at.is_(None),
            ClientLoginCode.expires_at > now,
        )
        .with_for_update()
    )).scalars().all()

    if not rows or any(r.attempts >= MAX_CODE_ATTEMPTS for r in rows):
        raise invalid_code()

    wanted = _code_hash(challenge_id, code)
    match = next((r for r in rows if hmac.compare_digest(r.code_hash, wanted)), None)
    if match is None:
        for r in rows:
            r.attempts += 1
        await db.commit()
        raise invalid_code()

    accounts = await _login_accounts(db, match)
    agencies = await _agency_choices(db, {c.tenant_id for c in accounts})

    ticket = secrets.token_urlsafe(32)
    match.ticket_hash = keyed_hash("ticket", ticket)
    match.ticket_expires_at = now + timedelta(minutes=TICKET_TTL_MINUTES)
    for r in rows:
        r.consumed_at = now
    await db.commit()
    return ticket, agencies


async def complete_login(db: AsyncSession, ticket: str, tenant_id: int, password: str) -> Client:
    """
    Checks the chosen agency's password against the pass. Returns the client;
    the caller applies the usual account-state checks and issues the token.
    """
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

    if row is None or row.ticket_attempts >= MAX_PASSWORD_ATTEMPTS:
        verify_password(password, _dummy_password_hash())
        raise sign_in_expired()

    accounts = await _login_accounts(db, row, tenant_id=tenant_id)
    client = accounts[0] if accounts else None
    if client is None:
        verify_password(password, _dummy_password_hash())
        ok = False
    else:
        ok = verify_password(password, client.password_hash)

    if not ok:
        row.ticket_attempts += 1
        await db.commit()
        raise invalid_password()

    row.ticket_expires_at = now  # one use
    return client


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
