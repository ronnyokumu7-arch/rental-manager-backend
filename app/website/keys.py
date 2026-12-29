"""Website keys: make one, and turn a key sent by a website into its agency.

A website sends its key in the X-Site-Key header. Only the SHA-256 hash is
stored. The lookup runs under a narrow RLS setting (app.public_token_hash) that
lets the key row match its own hash and nothing else; the session is then
narrowed to that one agency. It is never left in system mode.
"""
from __future__ import annotations

import hashlib
import secrets
from datetime import datetime, timedelta, timezone

from fastapi import Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import AuthenticationError, NotFoundError
from app.db.database import set_rls_context
from app.models.tenants import Tenant
from app.website.models import WebsiteKey

KEY_PREFIX = "rgw_"
HEADER = "X-Site-Key"
# last_used_at is written at most this often, so reads don't write on every call.
TOUCH_EVERY = timedelta(minutes=15)


def new_key() -> str:
    return KEY_PREFIX + secrets.token_urlsafe(32)


def hash_key(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def key_from_request(request: Request) -> str:
    key = (request.headers.get(HEADER) or "").strip()
    if not key.startswith(KEY_PREFIX) or len(key) > 120:
        raise AuthenticationError(
            title="Website Key Missing",
            message="This website isn't connected. Add its website key and try again.",
        )
    return key


def rate_key(request: Request) -> str:
    """Rate limits count per website key (all customers reach us through the website's server)."""
    key = (request.headers.get(HEADER) or "").strip()
    return "site:" + (hash_key(key)[:24] if key else "none")


async def agency_for_key(db: AsyncSession, key: str) -> int:
    """The agency (tenant id) that owns this key. The session is left narrowed to it."""
    digest = hash_key(key)
    await set_rls_context(db, public_token_hash=digest)
    row = (await db.execute(
        select(WebsiteKey).where(WebsiteKey.key_hash == digest, WebsiteKey.revoked_at.is_(None))
    )).scalars().first()
    if row is None:
        raise AuthenticationError(
            title="Website Key Not Recognised",
            message="This website key isn't valid any more. Make a new one in Rental Garage.",
        )
    tenant_id = row.tenant_id
    await set_rls_context(db, tenant_id=tenant_id)

    tenant = (await db.execute(select(Tenant).where(Tenant.id == tenant_id))).scalars().first()
    if tenant is None or not tenant.is_active or tenant.is_archived:
        raise NotFoundError(title="Website Unavailable", message="This website is not available right now.")

    now = datetime.now(timezone.utc)
    key_row = (await db.execute(select(WebsiteKey).where(WebsiteKey.id == row.id))).scalars().first()
    if key_row is not None and (key_row.last_used_at is None or now - key_row.last_used_at > TOUCH_EVERY):
        key_row.last_used_at = now
        await db.commit()
    return tenant_id
