"""My Profile for agency staff and platform admins: sign-in history, and
changing the password or sign-in email while signed in.

Both changes prove the current password first; wrong ones count toward the
same 5-tries lockout as sign-in. Each change signs out every other device and
forgets the other remembered devices (their stamp no longer matches). The
device making the change stays signed in, and stays remembered if it was.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from typing import List, Optional

from fastapi import APIRouter, BackgroundTasks, Depends, Header, Request, Response
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import BadRequestError, ConflictError, RateLimitedError, ServerError, ValidationFailedError
from app.core.limiter import limiter
from app.core.login_codes import CODE_TTL, LoginCodes, mask_email, new_code
from app.core.security import get_password_hash, verify_password
from app.db.database import get_db, set_rls_context
from app.dependencies.auth import get_current_user
from app.models.refresh_tokens import RefreshToken
from app.models.user_device import UserDevice
from app.models.users import User
from app.schemas.auth import (
    ChangeMyEmailRequest,
    ChangeMyPasswordRequest,
    ConfirmMyEmailRequest,
    LoginCodeChallengeOut,
    SignInOut,
    TokenOut,
)
from app.services import user_devices
from app.services._email.auth import (
    send_email_change_code_email,
    send_email_changed_email,
    send_password_changed,
)
from app.services.activity_log import ActivityLogService
from app.services.cache import invalidate_user_cache
from app.services.sign_in_history import request_ip

from .session import REFRESH_COOKIE_NAME, SIGN_INS, _count_failure, _start_session, _user_context

router = APIRouter()
logger = logging.getLogger(__name__)

EMAIL_CODES = LoginCodes("staff_email")

_LOCKED_OUT = RateLimitedError(
    title="Account Temporarily Locked",
    message="Too many wrong attempts. You have been signed out. Try again in 15 minutes, or reset your password.",
)
_EMAIL_CODE_EXPIRED = BadRequestError(
    title="Code Expired",
    message="This email change has expired. Start again to get a new code.",
)


def _now() -> datetime:
    return datetime.now(timezone.utc)


async def _revoke_all_sessions(db: AsyncSession, user_id: int, now: datetime) -> int:
    """End every session; tokens replaced by a refresh lose their grace window too."""
    result = await db.execute(
        update(RefreshToken)
        .where(RefreshToken.user_id == user_id, RefreshToken.revoked.is_(False))
        .values(revoked=True, revoked_at=now)
        .execution_options(synchronize_session=False)
    )
    await db.execute(
        update(RefreshToken)
        .where(RefreshToken.user_id == user_id, RefreshToken.rotated_at.is_not(None))
        .values(rotated_at=None)
        .execution_options(synchronize_session=False)
    )
    return result.rowcount or 0


async def _lock_out(db: AsyncSession, response: Response, user: User, now: datetime) -> None:
    """The lockout was just reached from a signed-in session: end every session."""
    await _revoke_all_sessions(db, user.id, now)
    await db.commit()
    response.delete_cookie(REFRESH_COOKIE_NAME, path="/")
    raise _LOCKED_OUT


async def _prove_password(db: AsyncSession, response: Response, user: User, password: str, now: datetime) -> None:
    if user.password_hash and await asyncio.to_thread(verify_password, password, user.password_hash):
        return
    if await _count_failure(db, user, now):
        await _user_context(db, user)
        await _lock_out(db, response, user, now)
    raise ValidationFailedError(
        title="Wrong Password",
        message="Your current password is incorrect.",
        field_errors={"current_password": "Incorrect password"},
    )


async def _this_device(db: AsyncSession, user: User, raw: Optional[str], now: datetime) -> Optional[UserDevice]:
    """The remembered device making the change, looked up before the stamp changes."""
    return await user_devices.find_active(db, user, raw, now) if raw else None


async def _email_taken(db: AsyncSession, user: User, email: str) -> bool:
    """Emails are unique across the whole platform, so look beyond this agency."""
    await set_rls_context(db, public_email=email)
    found = (
        await db.execute(select(User.id).where(func.lower(User.email) == email, User.id != user.id))
    ).first()
    await _user_context(db, user)
    return found is not None


@router.get("/me/sign-ins", response_model=List[SignInOut])
@limiter.limit("30/minute")
async def my_sign_ins(
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """The last 20 sign-ins and failed attempts on this account (90 days)."""
    return await SIGN_INS.recent(db, current_user.id, _now())


@router.post("/me/password", response_model=TokenOut)
@limiter.limit("5/minute")
async def change_my_password(
    request: Request,
    response: Response,
    payload: ChangeMyPasswordRequest,
    background_tasks: BackgroundTasks,
    x_device_token: Optional[str] = Header(default=None, max_length=256),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Change password; returns fresh tokens for this device (older ones stop working)."""
    user = current_user
    now = _now()
    await _prove_password(db, response, user, payload.current_password, now)
    if await asyncio.to_thread(verify_password, payload.new_password, user.password_hash):
        raise ValidationFailedError(
            title="Password Reused",
            message="Your new password must be different from your current password.",
            field_errors={"new_password": "Must be different from your current password"},
        )

    device = await _this_device(db, user, x_device_token, now)
    user.password_hash = await asyncio.to_thread(get_password_hash, payload.new_password)
    user.password_changed_at = now  # every access token issued before now stops working
    ended = await _revoke_all_sessions(db, user.id, now)
    if device is not None:
        user_devices.touch(device, user, request_ip(request), now)  # this one stays remembered

    await ActivityLogService.log(
        db=db,
        tenant_id=user.tenant_id or 0,
        user_id=user.id,
        action="change_password_self",
        target_type="user",
        target_id=user.id,
        details={"other_sessions_ended": ended},
    )
    out = await _start_session(request, response, db, user, device is not None, now, device)
    logger.info("staff_password_changed user_id=%s sessions_ended=%s", user.id, ended)
    background_tasks.add_task(send_password_changed, user.email, user.full_name)
    return out


@router.post("/me/email", response_model=LoginCodeChallengeOut)
@limiter.limit("5/minute")
async def start_email_change(
    request: Request,
    response: Response,
    payload: ChangeMyEmailRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Step 1: email a code to the new address. Nothing changes until it's entered."""
    user = current_user
    now = _now()
    new_email = payload.new_email
    if new_email == (user.email or "").lower():
        raise ValidationFailedError(
            title="Same Email",
            message="That's already your sign-in email.",
            field_errors={"new_email": "That's already your email"},
        )
    await _prove_password(db, response, user, payload.current_password, now)
    if await _email_taken(db, user, new_email):
        raise ConflictError(title="Email Already In Use", message="This email is already in use by another account.")

    code = new_code()
    challenge = EMAIL_CODES.issue_challenge(
        user.id, user.tenant_id, new_email, user_devices.account_stamp(user), code, now
    )
    minutes = int(CODE_TTL.total_seconds() // 60)
    if not await send_email_change_code_email(new_email, user.full_name, code, minutes):
        raise ServerError(title="Code Not Sent", message="We couldn't email the code. Please try again in a minute.")
    logger.info("staff_email_change_code_sent user_id=%s", user.id)
    return LoginCodeChallengeOut(challenge=challenge, sent_to=mask_email(new_email), expires_in_minutes=minutes)


@router.post("/me/email/confirm", response_model=TokenOut)
@limiter.limit("10/minute")
async def confirm_email_change(
    request: Request,
    response: Response,
    payload: ConfirmMyEmailRequest,
    background_tasks: BackgroundTasks,
    x_device_token: Optional[str] = Header(default=None, max_length=256),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Step 2: the code from the new inbox. Wrong codes count toward the lockout."""
    user = current_user
    now = _now()
    read = EMAIL_CODES.read_challenge(payload.challenge)
    if read is None:
        raise _EMAIL_CODE_EXPIRED
    account_id, tenant_id, claims = read
    # Only for this account, and only while its email and password are unchanged
    # (so each code works once: the change itself changes the stamp).
    if (
        account_id != user.id
        or tenant_id != user.tenant_id
        or claims.get("pwd") != user_devices.account_stamp(user)
        or not isinstance(claims.get("email"), str)
    ):
        raise _EMAIL_CODE_EXPIRED

    if not EMAIL_CODES.code_matches(claims, user.id, payload.code):
        if await _count_failure(db, user, now):
            await _user_context(db, user)
            await _lock_out(db, response, user, now)
        raise ValidationFailedError(
            title="Wrong Code",
            message="That code isn't right. Check the latest email and try again.",
            field_errors={"code": "That code isn't right"},
        )

    new_email = claims["email"]
    old_email = user.email
    if await _email_taken(db, user, new_email):
        raise ConflictError(title="Email Already In Use", message="This email is already in use by another account.")

    device = await _this_device(db, user, x_device_token, now)
    user.email = new_email
    user.email_verified = True  # the code proved the inbox
    ended = await _revoke_all_sessions(db, user.id, now)
    if device is not None:
        user_devices.touch(device, user, request_ip(request), now)  # this one stays remembered
    await ActivityLogService.log(
        db=db,
        tenant_id=user.tenant_id or 0,
        user_id=user.id,
        action="change_email_self",
        target_type="user",
        target_id=user.id,
        details={"other_sessions_ended": ended},
    )
    try:
        out = await _start_session(request, response, db, user, device is not None, now, device)
    except IntegrityError:
        await db.rollback()
        raise ConflictError(title="Email Already In Use", message="This email is already in use by another account.")
    if user.tenant_id:
        await invalidate_user_cache(user.tenant_id)  # the team list shows emails
    logger.info("staff_email_changed user_id=%s sessions_ended=%s", user.id, ended)
    background_tasks.add_task(send_email_changed_email, old_email, user.full_name, new_email)
    return out
