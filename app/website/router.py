"""Public endpoints for an agency's own website: /api/v1/site/…

Called by the website's server (never a browser) with the X-Site-Key header.
Every answer comes from the key's agency only.
"""
from __future__ import annotations

import hashlib
import hmac
import logging
from datetime import datetime, timedelta, timezone
from typing import Literal, Optional

from fastapi import APIRouter, BackgroundTasks, Depends, Query, Request
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, EmailStr, Field, field_validator, model_validator
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.errors import BadRequestError, NotFoundError, RateLimitedError
from app.core.limiter import limiter
from app.core.phone import normalize_phone
from app.core.standard_text import person_name
from app.db.database import AsyncSessionLocal, get_db, set_system_rls_context
from app.models.notifications import NotificationPriority, NotificationType
from app.models.users import User, UserRole
from app.services.notification import NotificationService
from app.website import service
from app.website.keys import agency_for_key, key_from_request, rate_key
from app.website.models import WebsiteEnquiry

logger = logging.getLogger(__name__)
settings = get_settings()
router = APIRouter(prefix="/site", tags=["agency website"])

MAX_HIRE_DAYS = 366
MAX_DAYS_AHEAD = 365
# One customer (as told by the website) may send this many requests an hour.
ENQUIRIES_PER_CUSTOMER_HOUR = 5


async def _agency(request: Request, db: AsyncSession) -> int:
    return await agency_for_key(db, key_from_request(request))


def _aware(moment: datetime) -> datetime:
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def _check_window(pickup: datetime, ret: datetime) -> tuple[datetime, datetime]:
    pickup, ret = _aware(pickup), _aware(ret)
    now = datetime.now(timezone.utc)
    if ret <= pickup:
        raise BadRequestError(title="Check Your Dates", message="The return must be after the pickup.")
    if pickup < now - timedelta(hours=1):
        raise BadRequestError(title="Check Your Dates", message="The pickup can't be in the past.")
    if pickup > now + timedelta(days=MAX_DAYS_AHEAD):
        raise BadRequestError(title="Check Your Dates", message="Choose a pickup within the next 12 months.")
    if ret - pickup > timedelta(days=MAX_HIRE_DAYS):
        raise BadRequestError(title="Check Your Dates", message="Hires can be up to 12 months long.")
    return pickup, ret


@router.get("/fleet")
@limiter.limit("120/minute", key_func=rate_key)
async def site_fleet(request: Request, db: AsyncSession = Depends(get_db)):
    """The agency's listed cars, one entry per make + model + seats."""
    tenant_id = await _agency(request, db)
    return await service.fleet(db, tenant_id)


@router.get("/availability")
@limiter.limit("120/minute", key_func=rate_key)
async def site_availability(
    request: Request,
    pickup_at: datetime = Query(...),
    return_at: datetime = Query(...),
    db: AsyncSession = Depends(get_db),
):
    """How many cars of each group are free for these dates (no customer details needed)."""
    pickup, ret = _check_window(pickup_at, return_at)
    tenant_id = await _agency(request, db)
    return await service.availability(db, tenant_id, pickup, ret)


@router.get("/photos/{photo_id}")
@limiter.limit("600/minute", key_func=rate_key)
async def site_photo(request: Request, photo_id: int, db: AsyncSession = Depends(get_db)):
    """A listed car's photo. The website's server fetches it and serves it from its own address."""
    from app.routers.files import SIGNED_URL_TTL_SECONDS, stored_file_response
    from app.services.storage import get_backend

    tenant_id = await _agency(request, db)
    photo = await service.photo_for_site(db, tenant_id, photo_id)
    marker = "/files/"
    if photo is None or marker not in photo.url:
        raise NotFoundError(title="Photo Not Found", message="This photo isn't available.")
    relative = photo.url.split(marker, 1)[1].split("?", 1)[0]
    parts = relative.split("/")
    if len(parts) != 3 or parts[0] != f"tenant_{tenant_id}" or ".." in relative:
        raise NotFoundError(title="Photo Not Found", message="This photo isn't available.")
    signed = get_backend().signed_url(relative, ttl_seconds=SIGNED_URL_TTL_SECONDS)
    if signed:
        return RedirectResponse(signed, status_code=302)
    return stored_file_response(tenant_id, parts[1], parts[2])


# ─── Requests from the website ───────────────────────────────────────────────

class EnquiryIn(BaseModel):
    service: Literal["self_drive", "with_driver", "airport_pickup"]
    group_key: Optional[str] = Field(default=None, max_length=160)
    pickup_place: str = Field(..., min_length=2, max_length=160)
    pickup_at: datetime
    return_at: Optional[datetime] = None
    flight: Optional[str] = Field(default=None, max_length=40)
    quoted_total: Optional[int] = Field(default=None, ge=0, le=100_000_000)
    full_name: str = Field(..., min_length=2, max_length=120)
    phone: str = Field(..., min_length=7, max_length=40)
    email: Optional[EmailStr] = None
    emergency_name: Optional[str] = Field(default=None, max_length=120)
    emergency_phone: Optional[str] = Field(default=None, max_length=40)
    message: Optional[str] = Field(default=None, max_length=1000)
    # The customer's address as the website saw it; only a keyed hash is kept.
    customer_ip: Optional[str] = Field(default=None, max_length=64)

    @field_validator("full_name", "pickup_place", "flight", "emergency_name", "message", "phone", "emergency_phone")
    @classmethod
    def _trim(cls, v):
        return v.strip() if isinstance(v, str) else v

    @model_validator(mode="after")
    def _dates(self):
        if self.service != "airport_pickup" and self.return_at is None:
            raise ValueError("Choose a return date")
        return self


def _customer_hash(tenant_id: int, ip: Optional[str]) -> Optional[str]:
    if not ip:
        return None
    return hmac.new(settings.SECRET_KEY.encode(), f"site-enquiry:{tenant_id}:{ip}".encode(), hashlib.sha256).hexdigest()


async def _notify_staff_bg(tenant_id: int, enquiry_id: int, title: str, message: str) -> None:
    """Tell the agency's admins, in its own session after the request is saved. Best effort."""
    try:
        async with AsyncSessionLocal() as db:
            await set_system_rls_context(db)
            admins = (await db.execute(
                select(User.id).where(
                    User.tenant_id == tenant_id,
                    User.role == UserRole.tenant_admin,
                    User.is_active == True,  # noqa: E712
                    User.is_suspended == False,  # noqa: E712
                )
            )).scalars().all()
            if admins:
                await NotificationService.create(
                    db=db,
                    tenant_id=tenant_id,
                    user_ids=list(admins),
                    type=NotificationType.booking,
                    priority=NotificationPriority.high,
                    title=title,
                    message=message,
                    action_url="/dashboard/website",
                    payload={"website_enquiry_id": enquiry_id, "action_label": "View request"},
                )
                await db.commit()
    except Exception:
        logger.exception("Failed to notify staff of website request %s (tenant %s)", enquiry_id, tenant_id)


@router.post("/enquiries", status_code=201)
@limiter.limit("60/hour", key_func=rate_key)
async def site_enquiry(
    request: Request,
    body: EnquiryIn,
    background: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
):
    """A customer's request. Saved for the agency to call back; it never holds a car."""
    tenant_id = await _agency(request, db)
    pickup = _aware(body.pickup_at)
    ret = _aware(body.return_at) if body.return_at else None
    if ret is not None:
        pickup, ret = _check_window(pickup, ret)
    elif pickup < datetime.now(timezone.utc) - timedelta(hours=1):
        raise BadRequestError(title="Check Your Dates", message="The pickup can't be in the past.")

    visitor = _customer_hash(tenant_id, body.customer_ip)
    if visitor:
        recent = await db.scalar(
            select(func.count(WebsiteEnquiry.id)).where(
                WebsiteEnquiry.tenant_id == tenant_id,
                WebsiteEnquiry.ip_hash == visitor,
                WebsiteEnquiry.created_at >= datetime.now(timezone.utc) - timedelta(hours=1),
            )
        )
        if (recent or 0) >= ENQUIRIES_PER_CUSTOMER_HOUR:
            raise RateLimitedError(
                title="Too Many Requests",
                message="You've sent several requests already. We'll call you back soon, or message us on WhatsApp.",
            )

    car_label = None
    if body.group_key:
        for group in service.group_cars(await service.listed_cars(db, tenant_id)):
            if group.key == body.group_key:
                car_label = f"{group.make} {group.model} · {group.seats} seats"
                break

    enquiry = WebsiteEnquiry(
        tenant_id=tenant_id,
        service=body.service,
        group_key=body.group_key,
        car_label=car_label,
        pickup_place=body.pickup_place,
        pickup_at=pickup,
        return_at=ret,
        flight=body.flight or None,
        quoted_total=body.quoted_total,
        full_name=person_name(body.full_name),
        phone=normalize_phone(body.phone),
        email=str(body.email).lower() if body.email else None,
        emergency_name=person_name(body.emergency_name) or None,
        emergency_phone=normalize_phone(body.emergency_phone) or None,
        message=body.message or None,
        ip_hash=visitor,
    )
    db.add(enquiry)
    await db.commit()
    await db.refresh(enquiry)

    what = car_label or {"self_drive": "a car", "with_driver": "a car with a driver", "airport_pickup": "an airport pickup"}[body.service]
    background.add_task(
        _notify_staff_bg, tenant_id, enquiry.id, "New website request", f"{enquiry.full_name} asked for {what}.",
    )
    return {"received": True}
