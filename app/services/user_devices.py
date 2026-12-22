"""Remembered devices for agency staff. See app/models/user_device.py.

Callers must already have the staff member's RLS identity set (their user and
agency), so every read and write stays inside that agency.
"""
from __future__ import annotations

import hashlib
import re
import secrets
from datetime import datetime, timedelta
from typing import List, Optional

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.login_codes import secret_stamp
from app.models.refresh_tokens import RefreshToken
from app.models.user_device import UserDevice
from app.models.users import User

MAX_REMEMBERED_DEVICES = 5
# Like linked devices in a messaging app: unused this long, a device drops off.
DEVICE_IDLE_LIMIT = timedelta(days=7)


def _hash(raw: str) -> str:
    return hashlib.sha256(raw.strip().encode()).hexdigest()


def account_stamp(user: User) -> str:
    """Changes when the email or the password does, which forgets every device."""
    return secret_stamp(f"{(user.email or '').lower()}|{user.password_hash or ''}")


_BROWSERS = (
    ("Edg/", "Edge"),
    ("OPR/", "Opera"),
    ("SamsungBrowser/", "Samsung Internet"),
    ("Firefox/", "Firefox"),
    ("FxiOS/", "Firefox"),
    ("CriOS/", "Chrome"),
    ("Chrome/", "Chrome"),
    ("Safari/", "Safari"),
)
_SYSTEMS = (
    (re.compile(r"iPhone"), "iPhone"),
    (re.compile(r"iPad"), "iPad"),
    (re.compile(r"Android"), "Android"),
    (re.compile(r"Windows"), "Windows"),
    (re.compile(r"Mac OS X|Macintosh"), "Mac"),
    (re.compile(r"CrOS"), "Chromebook"),
    (re.compile(r"Linux"), "Linux"),
)


def device_label(user_agent: Optional[str]) -> str:
    """A plain name people recognise, e.g. "Chrome on Windows"."""
    ua = user_agent or ""
    browser = next((name for marker, name in _BROWSERS if marker in ua), "Browser")
    system = next((name for pattern, name in _SYSTEMS if pattern.search(ua)), None)
    return f"{browser} on {system}" if system else browser


def _active(user: User, now: datetime):
    return (
        UserDevice.user_id == user.id,
        UserDevice.removed_at.is_(None),
        UserDevice.last_used_at > now - DEVICE_IDLE_LIMIT,
        UserDevice.account_stamp == account_stamp(user),
    )


async def list_active(db: AsyncSession, user: User, now: datetime) -> List[UserDevice]:
    rows = await db.execute(select(UserDevice).where(*_active(user, now)).order_by(UserDevice.last_used_at.desc()))
    return list(rows.scalars().all())


async def find_active(db: AsyncSession, user: User, raw: Optional[str], now: datetime) -> Optional[UserDevice]:
    if not raw:
        return None
    rows = await db.execute(select(UserDevice).where(UserDevice.token_hash == _hash(raw), *_active(user, now)))
    return rows.scalar_one_or_none()


async def remember(
    db: AsyncSession, user: User, user_agent: Optional[str], ip: Optional[str], now: datetime
) -> tuple[UserDevice, str]:
    """Add a device; returns (row, raw secret for the browser). Caller checks the limit first."""
    raw = secrets.token_urlsafe(32)
    device = UserDevice(
        tenant_id=user.tenant_id,
        user_id=user.id,
        token_hash=_hash(raw),
        account_stamp=account_stamp(user),
        label=device_label(user_agent),
        user_agent=(user_agent or "")[:500] or None,
        first_ip=ip,
        last_ip=ip,
        created_at=now,
        last_used_at=now,
    )
    db.add(device)
    await db.flush()
    return device, raw


def touch(device: UserDevice, user: User, ip: Optional[str], now: datetime) -> None:
    device.last_used_at = now
    device.last_ip = ip or device.last_ip
    device.account_stamp = account_stamp(user)  # follows a one-off password rehash


async def remove(db: AsyncSession, device: UserDevice, by_user_id: Optional[int], now: datetime) -> int:
    """Forget a device and end every session started on it. Returns sessions ended."""
    device.removed_at = now
    device.removed_by_user_id = by_user_id
    result = await db.execute(
        update(RefreshToken)
        .where(RefreshToken.device_id == device.id, RefreshToken.revoked.is_(False))
        .values(revoked=True, revoked_at=now)
        .execution_options(synchronize_session=False)
    )
    return result.rowcount or 0


async def remove_all(db: AsyncSession, user: User, by_user_id: Optional[int], now: datetime) -> int:
    """Forget every device of this person (e.g. after a password reset)."""
    result = await db.execute(
        update(UserDevice)
        .where(UserDevice.user_id == user.id, UserDevice.removed_at.is_(None))
        .values(removed_at=now, removed_by_user_id=by_user_id)
        .execution_options(synchronize_session=False)
    )
    return result.rowcount or 0
