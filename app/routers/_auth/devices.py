"""Remembered devices: each person manages their own; agency admins manage their staff's.

GET    /auth/devices                         your remembered devices
DELETE /auth/devices/{device_id}             forget one (ends its sessions)
GET    /auth/devices/users/{user_id}         a team member's devices (agency admins)
DELETE /auth/devices/users/{user_id}/{id}    forget a team member's device

Agency owners are protected: only they (or a platform admin) manage theirs.
"""
from datetime import datetime, timezone
from typing import List, Optional

from fastapi import APIRouter, Depends, Header, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import NotFoundError
from app.core.limiter import limiter
from app.db.database import get_db
from app.dependencies.auth import get_current_user
from app.dependencies.rbac import require_role
from app.models.users import User, UserRole
from app.routers.user._helpers import _enforce_staff_permission, _get_user_or_404
from app.schemas.auth import DeviceOut
from app.services import user_devices

router = APIRouter()
admin_or_above = Depends(require_role([UserRole.super_admin, UserRole.tenant_admin]))

_GONE = NotFoundError(title="Device Not Found", message="That device was already removed. Refresh the list.")


def _out(devices, current_hash: Optional[str]) -> List[DeviceOut]:
    return [
        DeviceOut(
            id=d.id,
            label=d.label,
            created_at=d.created_at,
            last_used_at=d.last_used_at,
            last_ip=d.last_ip,
            is_current=current_hash is not None and d.token_hash == current_hash,
        )
        for d in devices
    ]


def _current_hash(device_token: Optional[str]) -> Optional[str]:
    return user_devices._hash(device_token) if device_token else None


@router.get("/devices", response_model=List[DeviceOut])
@limiter.limit("30/minute")
async def my_devices(
    request: Request,
    x_device_token: Optional[str] = Header(default=None, max_length=256),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    now = datetime.now(timezone.utc)
    return _out(await user_devices.list_active(db, current_user, now), _current_hash(x_device_token))


@router.delete("/devices/{device_id}", status_code=status.HTTP_204_NO_CONTENT)
@limiter.limit("20/minute")
async def forget_my_device(
    request: Request,
    device_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    now = datetime.now(timezone.utc)
    device = next((d for d in await user_devices.list_active(db, current_user, now) if d.id == device_id), None)
    if device is None:
        raise _GONE
    await user_devices.remove(db, device, current_user.id, now)
    await db.commit()
    return None


async def _team_member(user_id: int, current_user: User, db: AsyncSession) -> User:
    target = await _get_user_or_404(user_id, db)
    if target.id != current_user.id:
        await _enforce_staff_permission(current_user, target, "manage devices of", db)
    return target


@router.get("/devices/users/{user_id}", response_model=List[DeviceOut])
@limiter.limit("30/minute")
async def team_member_devices(
    request: Request,
    user_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = admin_or_above,
):
    target = await _team_member(user_id, current_user, db)
    now = datetime.now(timezone.utc)
    return _out(await user_devices.list_active(db, target, now), None)


@router.delete("/devices/users/{user_id}/{device_id}", status_code=status.HTTP_204_NO_CONTENT)
@limiter.limit("20/minute")
async def forget_team_member_device(
    request: Request,
    user_id: int,
    device_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = admin_or_above,
):
    target = await _team_member(user_id, current_user, db)
    now = datetime.now(timezone.utc)
    device = next((d for d in await user_devices.list_active(db, target, now) if d.id == device_id), None)
    if device is None:
        raise _GONE
    await user_devices.remove(db, device, current_user.id, now)
    await db.commit()
    return None
