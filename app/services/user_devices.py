"""Remembered devices for agency staff. Rules: app/services/remembered_devices.py.

Callers must already have the staff member's RLS identity set (their user and
agency), so every read and write stays inside that agency.
"""
from __future__ import annotations

from datetime import datetime
from typing import List, Optional

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.login_codes import secret_stamp
from app.models.refresh_tokens import RefreshToken
from app.models.user_device import UserDevice
from app.models.users import User
from app.services.remembered_devices import (
    DEVICE_IDLE_LIMIT,
    MAX_REMEMBERED_DEVICES,
    DeviceBook,
    device_label,
    hash_secret as _hash,
)

__all__ = [
    "DEVICE_IDLE_LIMIT", "MAX_REMEMBERED_DEVICES", "device_label", "_hash", "account_stamp",
    "list_active", "find_active", "remember", "touch", "still_usable", "remove",
]

_book = DeviceBook(UserDevice, "user_id", RefreshToken)


def account_stamp(user: User) -> str:
    """Changes when the email or the password does, which forgets every device."""
    return secret_stamp(f"{(user.email or '').lower()}|{user.password_hash or ''}")


async def list_active(db: AsyncSession, user: User, now: datetime) -> List[UserDevice]:
    return await _book.list_active(db, user.id, account_stamp(user), now)


async def find_active(db: AsyncSession, user: User, raw: Optional[str], now: datetime) -> Optional[UserDevice]:
    return await _book.find_active(db, user.id, account_stamp(user), raw, now)


async def remember(
    db: AsyncSession, user: User, user_agent: Optional[str], ip: Optional[str], now: datetime
) -> tuple[UserDevice, str]:
    return await _book.remember(db, user.id, user.tenant_id, account_stamp(user), user_agent, ip, now)


def touch(device: UserDevice, user: User, ip: Optional[str], now: datetime) -> None:
    DeviceBook.touch(device, account_stamp(user), ip, now)


def still_usable(device: Optional[UserDevice], now: datetime) -> bool:
    return DeviceBook.still_usable(device, now)


async def remove(db: AsyncSession, device: UserDevice, by_user_id: Optional[int], now: datetime) -> int:
    """Forget a device and end every session started on it."""
    return await _book.remove(db, device, now, removed_by_user_id=by_user_id)
