"""Remembered devices, shared by every kind of account (agency staff, partners).

A device is one browser on one computer or phone: every tab of it is the same
device; a private window, another browser or cleared site data is a new one.
The browser keeps a random secret; only its SHA-256 hash is stored.

Like linked devices in a messaging app, a device drops off by itself after
DEVICE_IDLE_LIMIT without use. At most MAX_REMEMBERED_DEVICES are active per
person; at the limit, the person removes one to remember a new one. Each
device row carries a stamp of the account's email + password when it was
remembered, so changing either forgets every device.

Each kind of account keeps its own table and session table (separate
identities); DeviceBook holds the shared rules. Callers must already have the
account's RLS identity set.
"""
from __future__ import annotations

import hashlib
import re
import secrets
from datetime import datetime, timedelta
from typing import Any, List, Optional

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

MAX_REMEMBERED_DEVICES = 5
DEVICE_IDLE_LIMIT = timedelta(days=7)


def hash_secret(raw: str) -> str:
    return hashlib.sha256(raw.strip().encode()).hexdigest()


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


class DeviceBook:
    """The device rules for one device table, its owner column and its session table."""

    def __init__(self, device_model: Any, owner_field: str, session_model: Any):
        self.Device = device_model
        self.owner_field = owner_field
        self.Session = session_model

    def _owner(self):
        return getattr(self.Device, self.owner_field)

    def _active(self, owner_id: int, stamp: str, now: datetime):
        return (
            self._owner() == owner_id,
            self.Device.removed_at.is_(None),
            self.Device.last_used_at > now - DEVICE_IDLE_LIMIT,
            self.Device.account_stamp == stamp,
        )

    async def list_active(self, db: AsyncSession, owner_id: int, stamp: str, now: datetime) -> List[Any]:
        rows = await db.execute(
            select(self.Device).where(*self._active(owner_id, stamp, now)).order_by(self.Device.last_used_at.desc())
        )
        return list(rows.scalars().all())

    async def find_active(
        self, db: AsyncSession, owner_id: int, stamp: str, raw: Optional[str], now: datetime
    ) -> Optional[Any]:
        if not raw:
            return None
        rows = await db.execute(
            select(self.Device).where(self.Device.token_hash == hash_secret(raw), *self._active(owner_id, stamp, now))
        )
        return rows.scalar_one_or_none()

    async def remember(
        self,
        db: AsyncSession,
        owner_id: int,
        tenant_id: Optional[int],
        stamp: str,
        user_agent: Optional[str],
        ip: Optional[str],
        now: datetime,
    ) -> tuple[Any, str]:
        """Add a device; returns (row, raw secret for the browser). Caller checks the limit first."""
        raw = secrets.token_urlsafe(32)
        device = self.Device(
            tenant_id=tenant_id,
            token_hash=hash_secret(raw),
            account_stamp=stamp,
            label=device_label(user_agent),
            user_agent=(user_agent or "")[:500] or None,
            first_ip=ip,
            last_ip=ip,
            created_at=now,
            last_used_at=now,
        )
        setattr(device, self.owner_field, owner_id)
        db.add(device)
        await db.flush()
        return device, raw

    @staticmethod
    def touch(device: Any, stamp: str, ip: Optional[str], now: datetime) -> None:
        device.last_used_at = now
        device.last_ip = ip or device.last_ip
        device.account_stamp = stamp  # follows a one-off password rehash

    @staticmethod
    def still_usable(device: Any, now: datetime) -> bool:
        """For renewing a session started on this device."""
        if device is None or device.removed_at is not None:
            return False
        last = device.last_used_at
        if last.tzinfo is None:
            from datetime import timezone

            last = last.replace(tzinfo=timezone.utc)
        return last > now - DEVICE_IDLE_LIMIT

    async def remove(self, db: AsyncSession, device: Any, now: datetime, **removed_by: Any) -> int:
        """Forget a device and end every session started on it. Returns sessions ended."""
        device.removed_at = now
        for key, value in removed_by.items():
            setattr(device, key, value)
        result = await db.execute(
            update(self.Session)
            .where(self.Session.device_id == device.id, self.Session.revoked.is_(False))
            .values(revoked=True, revoked_at=now)
            .execution_options(synchronize_session=False)
        )
        # Tokens already replaced by a refresh lose their short grace window too.
        await db.execute(
            update(self.Session)
            .where(self.Session.device_id == device.id, self.Session.rotated_at.is_not(None))
            .values(rotated_at=None)
            .execution_options(synchronize_session=False)
        )
        return result.rowcount or 0
