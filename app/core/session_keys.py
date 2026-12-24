"""Tie access tokens to the sign-in they came from.

Every sign-in gets a random session key, stored on each of its refresh tokens
(a renewal keeps it). Its access tokens carry the key as the "sid" claim, and
each request checks that a live (not ended, not expired) token with that key
still exists. So signing out, removing a device or "sign out everywhere" stops
the other device on its next request, not when its hour-long token runs out.

Access tokens without "sid" (issued before this existed) are still accepted
until they expire, at most an hour after release.
"""
from __future__ import annotations

import secrets
from datetime import datetime, timezone
from typing import Any, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

SID_CLAIM = "sid"


def new_session_key() -> str:
    return secrets.token_urlsafe(24)


async def session_is_live(db: AsyncSession, token_model: Any, key: Optional[str]) -> bool:
    """True if a live token of this sign-in exists. The caller has set the
    account's RLS identity, so only its own tokens are visible."""
    if not isinstance(key, str) or not key or len(key) > 64:
        return False
    now = datetime.now(timezone.utc)
    row = await db.execute(
        select(token_model.id)
        .where(
            token_model.session_key == key,
            token_model.revoked.is_(False),
            token_model.expires_at > now,
        )
        .limit(1)
    )
    return row.first() is not None
