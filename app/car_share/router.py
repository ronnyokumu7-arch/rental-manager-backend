"""Public pages for shared cars: /api/v1/share/cars/{code}… and /api/v1/share/catalogue/{code}

Opened by anyone with the link (no sign-in). Every answer comes from the one
agency that owns the link, and only for a car that may still be shared.
Limits are per visitor address.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Literal, Optional

from fastapi import APIRouter, BackgroundTasks, Depends, Request
from fastapi.responses import RedirectResponse, Response
from pydantic import BaseModel, EmailStr, Field, field_validator
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.car_share import preview, service
from app.core.errors import NotFoundError, RateLimitedError
from app.core.limiter import client_ip, limiter
from app.core.phone import normalize_phone
from app.core.standard_text import person_name
from app.db.database import get_db
from app.website.models import WebsiteEnquiry
from app.website.router import ENQUIRIES_PER_CUSTOMER_HOUR, _check_window, _customer_hash, _notify_staff_bg

router = APIRouter(prefix="/share", tags=["car share links"])


@router.get("/cars/{code}")
@limiter.limit("120/minute")
async def shared_car(request: Request, code: str, db: AsyncSession = Depends(get_db)):
    """The shared car's page: photos, details, prices (unless "Ask for price") and the agency."""
    link, vehicle, tenant = await service.open_link(db, code)
    return await service.public_view(db, link, vehicle, tenant)


@router.get("/catalogue/{code}")
@limiter.limit("120/minute")
async def shared_catalogue(request: Request, code: str, db: AsyncSession = Depends(get_db)):
    """The agency's catalogue: every car it may share, one card each (tap = the car's own page)."""
    _link, tenant = await service.open_catalogue(db, code)
    return await service.public_catalogue(db, tenant)


@router.get("/cars/{code}/photos/{number}")
@limiter.limit("600/minute")
async def shared_car_photo(request: Request, code: str, number: int, db: AsyncSession = Depends(get_db)):
    """Photo `number` (1 = the cover) of a shared car."""
    from app.routers.files import SIGNED_URL_TTL_SECONDS, stored_file_response
    from app.services.storage import get_backend

    link, vehicle, tenant = await service.open_link(db, code)
    urls = await service.photo_urls(db, tenant.id, vehicle.id)
    missing = NotFoundError(title="Photo Not Found", message="This photo isn't available.")
    if number < 1 or number > len(urls):
        raise missing
    relative = preview.stored_relative(urls[number - 1], tenant.id)
    if relative is None:
        raise missing
    parts = relative.split("/")
    signed = get_backend().signed_url(relative, ttl_seconds=SIGNED_URL_TTL_SECONDS)
    if signed:
        return RedirectResponse(signed, status_code=302)
    return stored_file_response(tenant.id, parts[1], parts[2])


def _preview_response(jpeg: bytes | None) -> Response:
    if jpeg is None:
        raise NotFoundError(title="Photo Not Found", message="This link has no photo yet.")
    # Chat apps keep their own copy; an hour here is plenty for a burst of them.
    return Response(jpeg, media_type="image/jpeg", headers={"Cache-Control": "public, max-age=3600"})


# GET and HEAD: some link-preview robots ask HEAD first and skip the picture on a 405.
@router.api_route("/cars/{code}/preview.jpg", methods=["GET", "HEAD"])
@limiter.limit("120/minute")
async def shared_car_preview(request: Request, code: str, db: AsyncSession = Depends(get_db)):
    """The link-preview picture: the cover photo at 1200×630, a small JPEG WhatsApp accepts."""
    link, vehicle, tenant = await service.open_link(db, code)
    urls = await service.photo_urls(db, tenant.id, vehicle.id)
    return _preview_response(await preview.preview_jpeg(tenant.id, urls[:1]))


@router.api_route("/catalogue/{code}/preview.jpg", methods=["GET", "HEAD"])
@limiter.limit("120/minute")
async def shared_catalogue_preview(request: Request, code: str, db: AsyncSession = Depends(get_db)):
    """The catalogue's link-preview picture: up to three covers side by side, 1200×630."""
    _link, tenant = await service.open_catalogue(db, code)
    urls = await service.catalogue_cover_urls(db, tenant)
    return _preview_response(await preview.preview_jpeg(tenant.id, urls))


class SharedCarEnquiryIn(BaseModel):
    service: Literal["self_drive", "with_driver"] = "self_drive"
    pickup_place: str = Field(..., min_length=2, max_length=160)
    pickup_at: datetime
    return_at: datetime
    full_name: str = Field(..., min_length=2, max_length=120)
    phone: str = Field(..., min_length=7, max_length=40)
    email: Optional[EmailStr] = None
    message: Optional[str] = Field(default=None, max_length=1000)

    @field_validator("full_name", "pickup_place", "message", "phone")
    @classmethod
    def _trim(cls, v):
        return v.strip() if isinstance(v, str) else v


@router.post("/cars/{code}/enquiries", status_code=201)
@limiter.limit("20/hour")
async def shared_car_enquiry(
    request: Request,
    code: str,
    body: SharedCarEnquiryIn,
    background: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
):
    """A visitor asks for this car. It lands in the agency's Website requests; it never holds the car."""
    link, vehicle, tenant = await service.open_link(db, code)
    pickup, ret = _check_window(body.pickup_at, body.return_at)

    visitor = _customer_hash(tenant.id, client_ip(request))
    recent = await db.scalar(
        select(func.count(WebsiteEnquiry.id)).where(
            WebsiteEnquiry.tenant_id == tenant.id,
            WebsiteEnquiry.ip_hash == visitor,
            WebsiteEnquiry.created_at >= datetime.now(timezone.utc) - timedelta(hours=1),
        )
    )
    if (recent or 0) >= ENQUIRIES_PER_CUSTOMER_HOUR:
        raise RateLimitedError(
            title="Too Many Requests",
            message="You've sent several requests already. The agency will call you back soon.",
        )

    # Staff see exactly which car was shared (the plate stays inside the app).
    label = f"{service.car_label(vehicle)} ({vehicle.plate_number.upper()}) · shared link"
    enquiry = WebsiteEnquiry(
        tenant_id=tenant.id,
        service=body.service,
        group_key=None,
        car_label=label[:160],
        pickup_place=body.pickup_place,
        pickup_at=pickup,
        return_at=ret,
        full_name=person_name(body.full_name),
        phone=normalize_phone(body.phone),
        email=str(body.email).lower() if body.email else None,
        message=body.message or None,
        ip_hash=visitor,
    )
    db.add(enquiry)
    await db.commit()
    await db.refresh(enquiry)

    background.add_task(
        _notify_staff_bg,
        tenant.id,
        enquiry.id,
        "New request from a shared car",
        f"{enquiry.full_name} asked about the {service.car_label(vehicle)}.",
    )
    return {"received": True}
