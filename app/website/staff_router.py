"""The agency's side of its website, inside the app: /api/v1/website/…

- Website key: make one (shown once), see when it was last used, revoke it.
- Website requests: the list of requests customers sent, and their status.
- Listing check: which cars are on the website, and why the others aren't.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Literal, Optional

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import AuthorizationError, NotFoundError
from app.core.limiter import limiter
from app.db.database import get_db
from app.dependencies.subscription import require_active_subscription
from app.models.users import User, UserRole
from app.models.vehicles import Vehicle, VehicleStatus
from app.website.keys import hash_key, new_key
from app.website.models import WebsiteEnquiry, WebsiteEnquiryStatus, WebsiteKey
from app.website.service import LISTED_STATUSES

router = APIRouter(prefix="/website", tags=["agency website"])


def _admin(user: User) -> None:
    if user.role != UserRole.tenant_admin:
        raise AuthorizationError(
            title="Admins Only",
            message="Only an agency admin can manage the website key.",
        )


# ─── Website key ─────────────────────────────────────────────────────────────

class WebsiteKeyOut(BaseModel):
    id: int
    key_prefix: str
    label: Optional[str] = None
    created_at: datetime
    last_used_at: Optional[datetime] = None
    revoked_at: Optional[datetime] = None
    model_config = ConfigDict(from_attributes=True)


class WebsiteKeyCreate(BaseModel):
    label: Optional[str] = Field(default=None, max_length=80)


@router.get("/keys", response_model=list[WebsiteKeyOut])
@limiter.limit("60/minute")
async def list_keys(request: Request, db: AsyncSession = Depends(get_db), current_user: User = Depends(require_active_subscription)):
    _admin(current_user)
    rows = await db.execute(
        select(WebsiteKey).where(WebsiteKey.tenant_id == current_user.tenant_id).order_by(WebsiteKey.created_at.desc())
    )
    return rows.scalars().all()


@router.post("/keys", status_code=201)
@limiter.limit("10/hour")
async def create_key(
    request: Request,
    body: WebsiteKeyCreate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_active_subscription),
):
    """A new key. The full key is in this reply only: it can't be shown again."""
    _admin(current_user)
    key = new_key()
    row = WebsiteKey(
        tenant_id=current_user.tenant_id,
        key_hash=hash_key(key),
        key_prefix=key[:10],
        label=(body.label or "").strip() or None,
        created_by=current_user.id,
    )
    db.add(row)
    await db.commit()
    await db.refresh(row)
    return {"key": key, **WebsiteKeyOut.model_validate(row).model_dump(mode="json")}


@router.post("/keys/{key_id}/revoke", response_model=WebsiteKeyOut)
@limiter.limit("20/hour")
async def revoke_key(
    request: Request, key_id: int, db: AsyncSession = Depends(get_db), current_user: User = Depends(require_active_subscription),
):
    _admin(current_user)
    row = (await db.execute(
        select(WebsiteKey).where(WebsiteKey.id == key_id, WebsiteKey.tenant_id == current_user.tenant_id)
    )).scalars().first()
    if row is None:
        raise NotFoundError(title="Key Not Found", message="We couldn't find this website key.")
    if row.revoked_at is None:
        row.revoked_at = datetime.now(timezone.utc)
        await db.commit()
        await db.refresh(row)
    return row


# ─── Website requests ────────────────────────────────────────────────────────

class EnquiryOut(BaseModel):
    id: int
    status: WebsiteEnquiryStatus
    service: str
    group_key: Optional[str] = None
    car_label: Optional[str] = None
    pickup_place: str
    pickup_at: datetime
    return_at: Optional[datetime] = None
    flight: Optional[str] = None
    quoted_total: Optional[int] = None
    full_name: str
    phone: str
    email: Optional[str] = None
    emergency_name: Optional[str] = None
    emergency_phone: Optional[str] = None
    message: Optional[str] = None
    booking_id: Optional[int] = None
    created_at: datetime
    updated_at: datetime
    model_config = ConfigDict(from_attributes=True)


class EnquiryUpdate(BaseModel):
    status: WebsiteEnquiryStatus


@router.get("/enquiries")
@limiter.limit("60/minute")
async def list_enquiries(
    request: Request,
    status: Optional[WebsiteEnquiryStatus] = Query(default=None),
    limit: int = Query(default=100, ge=1, le=500),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_active_subscription),
):
    base = select(WebsiteEnquiry).where(WebsiteEnquiry.tenant_id == current_user.tenant_id)
    if status is not None:
        base = base.where(WebsiteEnquiry.status == status)
    rows = (await db.execute(base.order_by(WebsiteEnquiry.created_at.desc()).limit(limit))).scalars().all()
    counts = dict((await db.execute(
        select(WebsiteEnquiry.status, func.count(WebsiteEnquiry.id))
        .where(WebsiteEnquiry.tenant_id == current_user.tenant_id)
        .group_by(WebsiteEnquiry.status)
    )).all())
    return {
        "items": [EnquiryOut.model_validate(r).model_dump(mode="json") for r in rows],
        "counts": {s.value: int(counts.get(s, 0)) for s in WebsiteEnquiryStatus},
    }


@router.patch("/enquiries/{enquiry_id}", response_model=EnquiryOut)
@limiter.limit("60/minute")
async def update_enquiry(
    request: Request,
    enquiry_id: int,
    body: EnquiryUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_active_subscription),
):
    row = (await db.execute(
        select(WebsiteEnquiry).where(WebsiteEnquiry.id == enquiry_id, WebsiteEnquiry.tenant_id == current_user.tenant_id)
    )).scalars().first()
    if row is None:
        raise NotFoundError(title="Request Not Found", message="We couldn't find this website request.")
    row.status = body.status
    await db.commit()
    await db.refresh(row)
    return row


# ─── Which cars are on the website ───────────────────────────────────────────

HiddenReason = Literal["switched_off", "no_body_type", "no_seats", "no_daily_rate", "insurance_expired", "not_active"]


def hidden_reasons(car: Vehicle, now: datetime) -> list[str]:
    """Why a car isn't on the website (empty = it is). Same rules as service.listed_cars."""
    reasons = []
    if not car.show_on_website:
        reasons.append("switched_off")
    if car.status not in LISTED_STATUSES:
        reasons.append("not_active")
    if not car.body_type:
        reasons.append("no_body_type")
    if not car.seats:
        reasons.append("no_seats")
    if not car.daily_rate or car.daily_rate <= 0:
        reasons.append("no_daily_rate")
    if car.insurance_expiry is None or car.insurance_expiry <= now:
        reasons.append("insurance_expired")
    return reasons


@router.get("/listing")
@limiter.limit("60/minute")
async def listing_check(request: Request, db: AsyncSession = Depends(get_db), current_user: User = Depends(require_active_subscription)):
    now = datetime.now(timezone.utc)
    cars = (await db.execute(
        select(Vehicle).where(Vehicle.tenant_id == current_user.tenant_id, Vehicle.is_archived == False)  # noqa: E712
    )).scalars().all()
    out = [
        {"id": c.id, "make": c.make, "model": c.model, "plate_number": c.plate_number, "reasons": hidden_reasons(c, now)}
        for c in cars
    ]
    return {
        "listed": sum(1 for c in out if not c["reasons"]),
        "hidden": sum(1 for c in out if c["reasons"]),
        "cars": out,
    }
