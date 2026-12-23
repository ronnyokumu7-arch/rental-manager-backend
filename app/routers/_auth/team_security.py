"""A team member's sign-in security, for agency admins and platform admins.

GET  /auth/sign-ins/users/{user_id}          their last 20 sign-ins and failed attempts (90 days)
POST /auth/sessions/users/{user_id}/end-all  sign them out everywhere, at once

Same rules as their remembered devices: an agency admin sees only their own
agency's team, and only a platform admin acts on an agency owner.
"""
from datetime import datetime, timezone
from typing import List

from fastapi import APIRouter, Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import BadRequestError
from app.core.limiter import limiter
from app.db.database import get_db
from app.models.users import User
from app.schemas.auth import SignInOut
from app.services import user_devices
from app.services.activity_log import ActivityLogService
from app.services.cache import invalidate_user_cache

from .devices import _team_member, admin_or_above
from .profile import _revoke_all_sessions
from .session import SIGN_INS

router = APIRouter()


@router.get("/sign-ins/users/{user_id}", response_model=List[SignInOut])
@limiter.limit("30/minute")
async def team_member_sign_ins(
    request: Request,
    user_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = admin_or_above,
):
    target = await _team_member(user_id, current_user, db)
    return await SIGN_INS.recent(db, target.id, datetime.now(timezone.utc))


@router.post("/sessions/users/{user_id}/end-all")
@limiter.limit("10/minute")
async def sign_team_member_out_everywhere(
    request: Request,
    user_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = admin_or_above,
):
    """End every session and forget every remembered device; next sign-in needs a code."""
    if user_id == current_user.id:
        raise BadRequestError(
            title="Use My Profile",
            message="To sign yourself out of other devices, change your password on My Profile.",
        )
    target = await _team_member(user_id, current_user, db)
    now = datetime.now(timezone.utc)

    ended = await _revoke_all_sessions(db, target.id, now)
    devices = await user_devices.list_active(db, target, now)
    for device in devices:
        await user_devices.remove(db, device, current_user.id, now)
    target.sessions_ended_at = now  # their current access tokens stop working too
    await db.commit()

    if target.tenant_id:
        await invalidate_user_cache(target.tenant_id)
    await ActivityLogService.log(
        db=db, tenant_id=target.tenant_id or 0, user_id=current_user.id,
        action="sign_out_everywhere", target_type="user", target_id=target.id,
        details={"user_email": target.email, "sessions_ended": ended, "devices_forgotten": len(devices)},
    )
    await db.commit()

    return {
        "type": "success",
        "title": "Signed Out Everywhere",
        "message": f"{target.full_name} is signed out on every device. Their next sign-in needs an emailed code.",
        "sessions_ended": ended,
        "devices_forgotten": len(devices),
    }
