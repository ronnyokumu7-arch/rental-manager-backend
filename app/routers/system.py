# app/routers/system.py
"""
System Endpoints — cron triggers and manual daily task execution.

✅ ERROR SYSTEM: typed AppException subclasses (app.core.errors).
✅ AUDIT (Phase B): Scheduler failures no longer leak raw exception strings 
   to the client; they return a generic ServerError while logging the real error.
"""
import hmac
import os

from fastapi import APIRouter, Depends, Header, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import AuthorizationError, ServerError
from app.db.database import get_db  # ✅ Updated to async DB path
from app.core.limiter import limiter   # 🚨 Rate limiter
from app.models.users import User, UserRole
from app.services.daily_scheduler import DailySchedulerService
from app.core.config import get_settings
from app.services.activity_logs.service import ActivityLogService  # ✅ FIXED path

router = APIRouter(prefix="/system", tags=["system"])

# The cron job's shared secret. No built-in fallback: a well-known default would let
# anyone trigger the jobs. Unset = the cron path is off (super-admins can still run them).
CRON_SECRET = os.getenv("CRON_SECRET") or None

async def verify_system_access(
    x_cron_secret: str = Header(None, alias="X-Cron-Secret"),
    authorization: str = Header(None, alias="Authorization"),
    db: AsyncSession = Depends(get_db)
):
    """
    DUAL-AUTH SECURITY:
    1. If triggered by a Cron Job, it must pass the X-Cron-Secret header.
    2. If triggered manually from the UI, the user MUST be a super_admin.
    """
    # ✅ PATH A: Automated Cron Job (Bypasses JWT entirely)
    if CRON_SECRET and x_cron_secret and hmac.compare_digest(x_cron_secret.encode(), CRON_SECRET.encode()):
        return {"triggered_by": "cron_job", "user_id": None}

    # ✅ PATH B: Manual Admin Trigger (Requires JWT)
    if not authorization or not authorization.startswith("Bearer "):
        raise AuthorizationError(
            title="Access Denied",
            message="Not authorized. Requires Super Admin role or valid Cron Secret.",
        )

    token = authorization.split(" ")[1]
    settings = get_settings()

    # Safely get secret key and algorithm from settings
    secret_key = getattr(settings, "SECRET_KEY", None) or getattr(settings, "secret_key", None)
    algorithm = getattr(settings, "ALGORITHM", None) or getattr(settings, "algorithm", "HS256")

    if not secret_key:
        raise ServerError(
            title="Server Misconfiguration",
            message="Missing SECRET_KEY. Please check environment variables.",
        )

    try:
        # Try python-jose first (FastAPI standard), then fallback to PyJWT
        try:
            from jose import jwt, JWTError
            payload = jwt.decode(token, secret_key, algorithms=[algorithm])
        except ImportError:
            import jwt
            payload = jwt.decode(token, secret_key, algorithms=[algorithm])

        # Only staff access tokens may act as a super admin. Client and partner
        # tokens carry a CLIENT/PARTNER id in "sub", never a user id.
        if payload.get("type") != "access" or payload.get("sub_type") not in (None, "staff"):
            raise AuthorizationError(
                title="Invalid Token",
                message="Invalid token or unauthorized.",
            )

        user_id: str = payload.get("sub")
        if user_id is None:
            raise AuthorizationError(
                title="Invalid Token",
                message="Invalid token payload.",
            )

        # ✅ ASYNC USER LOOKUP
        stmt = select(User).where(User.id == int(user_id))
        result = await db.execute(stmt)
        user = result.scalars().first()

        if not user or user.role != UserRole.super_admin:
            raise AuthorizationError(
                title="Access Denied",
                message="Not authorized. Requires Super Admin role.",
            )

        # ✅ UPDATED: Return user_id for activity logging
        return {"triggered_by": "super_admin", "user_id": user.id}

    except AuthorizationError:
        raise
    except Exception:
        raise AuthorizationError(
            title="Invalid Token",
            message="Invalid token or unauthorized.",
        )

@router.post("/run-daily-tasks")
@limiter.limit("5/minute")  # 🚨 STRICT: System-wide task trigger
async def run_daily_tasks(
    request: Request,
    access: dict = Depends(verify_system_access),
    db: AsyncSession = Depends(get_db)
):
    """
    Manually or automatically triggers the daily compliance and financial checks.
    """
    try:
        # ✅ FIXED: awaited — the coroutine actually runs now
        await DailySchedulerService.run_daily_checks(db)

        # ✅ FIXED: removed tenant_id=0 audit log — it violated the
        # activity_logs.tenant_id FK and rolled back the entire run.
        # (Cron triggers are audited via Render/cron logs + per-tenant alerts.)

        # ✅ Commit everything the scheduler flushed (tasks + activity logs)
        await db.commit()

        return {
            "message": "Daily tasks generated successfully",
            "details": access
        }
    except Exception as e:
        await db.rollback()  # ✅ don't leave a poisoned session
        print(f"⚠️ Daily scheduler failed: {e}")
        # ✅ Phase B: Never leak raw exception strings to the client
        raise ServerError(
            title="Scheduler Failed",
            message="Daily tasks failed to run. Please check server logs.",
        )
