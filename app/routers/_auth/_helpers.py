# app/routers/auth/_helpers.py
"""
✅ Auth shared helpers — refresh token generation + reset token validation.

✅ ERROR SYSTEM: typed AppException subclasses (app.core.errors).
✅ SECURITY: generic copy for missing/used tokens (anti-enumeration);
   specific copy for expiry (leaks nothing). Every reset failure now carries
   a "Request New Link" action that walks the user back to /forgot-password.
"""
import hashlib
import secrets
from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from typing import Optional

from app.core.config import get_settings
from app.core.errors import BadRequestError, navigate_action
from app.models.password_reset import PasswordResetToken
from app.models.refresh_tokens import RefreshToken
from app.models.users import User

settings = get_settings()

# ✅ SINGLE SOURCE OF TRUTH: reset token TTL now comes from config
# (was hardcoded 15 min; default is now 60 min, env-overridable)
RESET_TOKEN_EXPIRE_MINUTES = settings.password_reset_token_expire_minutes

# ✅ Every reset failure leads the user back to recovery
_NEW_LINK_ACTION = navigate_action("Request a New Link", "/forgot-password")


async def generate_refresh_token(
    user_id: int,
    tenant_id: int,  # Required for tenant-scoped storage
    db: AsyncSession,
    user_agent: Optional[str] = None,  # Device/browser info
    ip_address: Optional[str] = None,  # Client IP
    expires_at: Optional[datetime] = None,  # Default: refresh_token_expire_days from now
    device_id: Optional[int] = None,  # The remembered device this session belongs to
    session_key: Optional[str] = None,  # The sign-in this token belongs to (kept on renewal)
) -> str:
    """
    Generates a secure opaque refresh token, hashes it for DB storage,
    and returns the raw token to be sent to the client.
    
    ✅ SECURITY: Uses SHA-256 hashing so DB leaks don't expose usable tokens.
    ✅ SECURITY: Enforces MAX_CONCURRENT_SESSIONS (evicts oldest on overflow).
    ✅ AUDIT: Captures user_agent and ip_address for session management UI.
    """
    # ✅ Enforce concurrent session limit (0 = unlimited)
    if settings.max_concurrent_sessions > 0:
        now = datetime.now(timezone.utc)
        active_stmt = (
            select(RefreshToken)
            .where(
                RefreshToken.user_id == user_id,
                RefreshToken.revoked == False,
                RefreshToken.expires_at > now,
            )
            .order_by(RefreshToken.created_at.desc())
        )
        active_result = await db.execute(active_stmt)
        active_sessions = list(active_result.scalars().all())

        # Keep (limit - 1) newest so that adding the new token hits the cap exactly
        excess = active_sessions[settings.max_concurrent_sessions - 1:]
        for old_session in excess:
            old_session.revoked = True
            old_session.revoked_at = now

    # Generate opaque token with 256 bits of entropy
    raw_token = secrets.token_urlsafe(32)
    token_hash = hashlib.sha256(raw_token.encode()).hexdigest()
    issued_at = datetime.now(timezone.utc)
    if expires_at is None:
        expires_at = issued_at + timedelta(days=settings.refresh_token_expire_days)

    db_token = RefreshToken(
        user_id=user_id,
        tenant_id=tenant_id,
        token_hash=token_hash,
        # Set here, not by the database (transaction start): the session's
        # lifetime is read back as expires_at - created_at when it renews.
        created_at=issued_at,
        expires_at=expires_at,
        device_id=device_id,
        session_key=session_key,
        user_agent=user_agent,
        ip_address=ip_address,
    )
    db.add(db_token)
    return raw_token


async def get_valid_reset_token_or_400(token: str, db: AsyncSession) -> PasswordResetToken:
    """
    Helper to validate token existence, usage status, and expiration.
    
    ✅ SECURITY: Generic message for missing/used tokens (prevents enumeration).
    ✅ SECURITY: Specific message for expiry (helps UX, leaks no user info).
    ✅ SECURITY: Hash comparison means DB leaks don't expose usable tokens.
    """
    token_hash = hashlib.sha256(token.strip().encode()).hexdigest()
    
    stmt = select(PasswordResetToken).where(
        PasswordResetToken.token_hash == token_hash,
        PasswordResetToken.used_at == None,
    )
    result = await db.execute(stmt)
    db_token = result.scalar_one_or_none()

    if not db_token:
        # Token doesn't exist or was already used — keep generic (anti-enumeration)
        raise BadRequestError(
            title="Reset Link Invalid",
            message="Invalid or expired reset link. Please request a new one.",
            action=_NEW_LINK_ACTION,
        )

    now = datetime.now(timezone.utc)
    expires_at = db_token.expires_at if db_token.expires_at.tzinfo else db_token.expires_at.replace(tzinfo=timezone.utc)

    if now > expires_at:
        # Expired — safe to be specific (reveals nothing about the user)
        raise BadRequestError(
            title="Reset Link Expired",
            message="This reset link has expired. Please request a new one.",
            action=_NEW_LINK_ACTION,
        )
    return db_token


async def get_active_user_or_400(user_id: int, db: AsyncSession) -> User:
    """
    Helper to verify user exists, is active, and not suspended.
    
    ✅ SECURITY: Returns generic error messages to prevent user enumeration.
    """
    stmt = select(User).where(User.id == user_id)
    result = await db.execute(stmt)
    user = result.scalar_one_or_none()

    # ✅ Block inactive AND suspended users (consistent with session.py)
    if not user or not user.is_active or user.is_suspended:
        raise BadRequestError(
            title="Reset Link Invalid",
            message="Invalid or expired reset link. Please request a new one.",
            action=_NEW_LINK_ACTION,
        )
    return user
