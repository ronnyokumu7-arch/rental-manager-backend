# app/routers/auth/password_reset.py
"""
✅ PASSWORD RESET — forgot / reset flows.

✅ ERROR SYSTEM: typed AppException subclasses (app.core.errors).
✅ AUDIT (Phase B):
  - forgot_password: email failures can no longer leak account existence
    (always returns the generic 200 — enumeration oracle closed).
  - reset_password: confirmation email failure no longer masks a successful
    reset (password already changed → response must say so).
"""
import hashlib
import secrets
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, Request, status
from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.brand import app_url
from app.schemas.standard_response import success
from app.core.config import get_settings
from app.core.errors import ValidationFailedError
from app.core.limiter import limiter
from app.core.security import get_password_hash, normalize_email, verify_password
from app.db.database import get_db, set_rls_context
from app.models.password_reset import PasswordResetToken
from app.models.refresh_tokens import RefreshToken
from app.models.users import User
from app.schemas.auth import ForgotPasswordRequest, ResetPasswordRequest
from app.services.activity_log import ActivityLogService
from app.services.email import send_password_reset_email, send_password_reset_success
# ✅ SINGLE SOURCE OF TRUTH: TTL imported from _helpers (backed by config),
# no local hardcoded copy
from ._helpers import (
    RESET_TOKEN_EXPIRE_MINUTES,
    get_active_user_or_400,
    get_valid_reset_token_or_400,
)

router = APIRouter()
settings = get_settings()

# ✅ IDENTICAL in every outcome — never leak account existence
_GENERIC_RESET_REPLY = {
    "type": "info",
    "title": "Check Your Email",
    "message": "If that email exists, a reset link has been sent",
}


@router.post("/forgot-password", status_code=status.HTTP_200_OK)
@limiter.limit(lambda: f"{settings.password_reset_rate_limit}/{settings.password_reset_rate_window}second")
async def forgot_password(
    request: Request,
    payload: ForgotPasswordRequest,
    db: AsyncSession = Depends(get_db),
):
    """
    Initiate password reset flow.
    
    ✅ SECURITY:
    - EmailStr in schema ensures valid format before DB query
    - Generic response prevents user enumeration
    - Deletes any existing unused tokens before creating new one
    - Token is hashed before storage (SHA-256)
    - ✅ TTL is configurable (default 60 min) via password_reset_token_expire_minutes
    - ✅ Phase B: email outage can NEVER change the response (oracle closed)
    """
    # ✅ Schema validation ensures email is valid format
    email = normalize_email(payload.email)
    await set_rls_context(db, public_email=email)
    
    stmt = select(User).where(func.lower(User.email) == email)
    result = await db.execute(stmt)
    user = result.scalar_one_or_none()
    
    # ✅ CRITICAL: Return generic message even if user doesn't exist (prevents enumeration)
    if not user or not user.is_active:
        return _GENERIC_RESET_REPLY

    # Delete any existing unused tokens for this user
    delete_stmt = delete(PasswordResetToken).where(
        PasswordResetToken.user_id == user.id,
        PasswordResetToken.used_at == None,
    )
    await db.execute(delete_stmt)
    await db.commit()

    # Generate new token
    raw_token = secrets.token_urlsafe(32)
    token_hash = hashlib.sha256(raw_token.encode()).hexdigest()
    expires_at = datetime.now(timezone.utc) + timedelta(minutes=RESET_TOKEN_EXPIRE_MINUTES)

    db_token = PasswordResetToken(
        user_id=user.id,
        token_hash=token_hash,
        expires_at=expires_at,
    )
    db.add(db_token)
    await db.commit()

    # Send email with reset link — ✅ failure must NEVER alter the response
    try:
        reset_link = f"{app_url()}/reset-password?token={raw_token}"
        await send_password_reset_email(
            to=user.email,
            full_name=user.full_name,
            reset_link=reset_link,
        )
    except Exception as e:
        print(f"⚠️ Password reset email failed for user {user.id}: {e}")

    return _GENERIC_RESET_REPLY


@router.post("/reset-password", status_code=status.HTTP_200_OK)
@limiter.limit("5/minute")
async def reset_password(
    request: Request,
    payload: ResetPasswordRequest,
    db: AsyncSession = Depends(get_db),
):
    """
    Complete password reset flow.
    
    ✅ SECURITY:
    - Validates token existence, usage status, and expiration
    - Verifies user is active before allowing reset
    - Prevents password reuse
    - ✅ REVOKES ALL ACTIVE SESSIONS (enforces LOGOUT_ON_PASSWORD_CHANGE)
    - Marks token as used after successful reset
    - Sends confirmation email to user
    - Schema enforces password strength requirements
    - Audit-logged for forensic trail
    """
    db_token = await get_valid_reset_token_or_400(payload.token, db)
    await set_rls_context(db, public_user_id=db_token.user_id)
    user = await get_active_user_or_400(db_token.user_id, db)

    # ✅ Prevent password reuse
    if verify_password(payload.new_password, user.password_hash):
        raise ValidationFailedError(
            title="Password Reused",
            message="Your new password must be different from your current password.",
            field_errors={"new_password": "Must be different from your current password"},
        )

    # Update password
    user.password_hash = get_password_hash(payload.new_password)
    # A reset proves the inbox, so it also lifts a lock from wrong passwords or codes.
    user.failed_login_attempts = 0
    user.account_locked_until = None

    # ✅ CRITICAL: Mark token as used and flush BEFORE bulk operations.
    # Without flush, the bulk DELETE below sees used_at=NULL in the DB and
    # deletes this row, causing StaleDataError on commit.
    db_token.used_at = datetime.now(timezone.utc)
    await db.flush()

    # ✅ CRITICAL: Kill ALL active sessions for this user.
    # A password reset implies potential account compromise — any existing
    # refresh token (including an attacker's) must not survive the reset.
    now = datetime.now(timezone.utc)
    revoke_result = await db.execute(
        update(RefreshToken)
        .where(
            RefreshToken.user_id == user.id,
            RefreshToken.revoked == False,
        )
        .values(revoked=True, revoked_at=now)
    )
    revoked_count = revoke_result.rowcount
    user.password_changed_at = now  # also ends older access tokens and grace-window refreshes
    await db.execute(
        update(RefreshToken)
        .where(RefreshToken.user_id == user.id, RefreshToken.rotated_at.is_not(None))
        .values(rotated_at=None)
    )

    # ✅ Defense in depth: purge any OTHER unused reset tokens.
    # Excludes the one we just marked used (flush persisted used_at != NULL).
    await db.execute(
        delete(PasswordResetToken).where(
            PasswordResetToken.user_id == user.id,
            PasswordResetToken.used_at == None,
        )
    )

    await db.commit()

    # ✅ Audit log for forensic trail
    await set_rls_context(db, tenant_id=user.tenant_id, public_user_id=user.id)
    await ActivityLogService.log(
        db=db,
        tenant_id=user.tenant_id,
        user_id=user.id,
        action="password_reset",
        target_type="user",
        target_id=user.id,
        details={"revoked_sessions": revoked_count},
    )

    # ✅ Phase B: confirmation email failure must never mask the successful reset
    try:
        await send_password_reset_success(
            to=user.email,
            full_name=user.full_name,
        )
    except Exception as e:
        print(f"⚠️ Password reset confirmation email failed for user {user.id}: {e}")

    return success(
        title="Password Updated",
        message="Password reset successfully. You can now log in with your new password.",
    )
