"""The agency's cancellation rules (used by guided cancel).

GET  /cancellation-rules   everyone on the team can read them
PUT  /cancellation-rules   owner and admins change them

Stored on tenant_profiles. An agency without a profile yet uses the defaults.
"""
from decimal import Decimal

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import AuthorizationError, BadRequestError
from app.core.limiter import limiter
from app.db.database import get_db
from app.dependencies.auth import get_current_user
from app.models.tenant_profile import TenantProfile
from app.models.users import User, UserRole
from app.services.activity_log import ActivityLogService
from app.services.cancellation import rules_for

router = APIRouter(prefix="/cancellation-rules", tags=["cancellation-rules"])


class CancelRulesBody(BaseModel):
    free_hours: int = Field(..., ge=0, le=720, description="Free to cancel until this many hours before pickup")
    late_fee_days: Decimal = Field(..., ge=0, le=30, decimal_places=1, description="Days' rental charged after that")
    no_show_percent: int = Field(..., ge=0, le=100, description="Share of the booking a no-show pays")


def _out(rules) -> CancelRulesBody:
    return CancelRulesBody(
        free_hours=rules.free_hours, late_fee_days=rules.late_fee_days, no_show_percent=rules.no_show_percent
    )


@router.get("", response_model=CancelRulesBody)
@limiter.limit("60/minute")
async def get_rules(
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    if current_user.tenant_id is None:
        raise BadRequestError(title="No Agency", message="Cancellation rules belong to an agency.")
    return _out(await rules_for(db, current_user.tenant_id))


@router.put("", response_model=CancelRulesBody)
@limiter.limit("20/minute")
async def put_rules(
    request: Request,
    body: CancelRulesBody,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    if current_user.tenant_id is None:
        raise BadRequestError(title="No Agency", message="Cancellation rules belong to an agency.")
    if not (current_user.role == UserRole.tenant_admin or getattr(current_user, "is_tenant_owner", False)):
        raise AuthorizationError(
            title="Owners and Admins Only",
            message="Only the agency owner or an admin can change the cancellation rules.",
        )
    profile = (
        await db.execute(
            select(TenantProfile).where(TenantProfile.tenant_id == current_user.tenant_id).with_for_update()
        )
    ).scalars().first()
    if not profile:
        raise BadRequestError(
            title="Business Profile Needed",
            message="Fill in your business profile in Settings first, then set your cancellation rules.",
        )
    before = await rules_for(db, current_user.tenant_id)
    profile.cancel_free_hours = body.free_hours
    profile.cancel_late_fee_days = body.late_fee_days
    profile.no_show_fee_percent = body.no_show_percent
    await ActivityLogService.log(
        db=db,
        tenant_id=current_user.tenant_id,
        user_id=current_user.id,
        action="cancellation_rules_changed",
        label="Cancellation Rules Changed",
        target_type="tenant",
        target_id=current_user.tenant_id,
        summary={
            "headline": (
                f"Cancellation rules: free until {body.free_hours}h before pickup, then "
                f"{body.late_fee_days.normalize():f} day(s)' rental; no-show pays {body.no_show_percent}%."
            ),
            "before": {
                "free_hours": before.free_hours,
                "late_fee_days": str(before.late_fee_days),
                "no_show_percent": before.no_show_percent,
            },
        },
        priority=2,
    )
    await db.commit()
    return _out(await rules_for(db, current_user.tenant_id))
