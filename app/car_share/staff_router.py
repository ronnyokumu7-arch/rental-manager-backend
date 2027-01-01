"""The agency's side of car share links: /api/v1/vehicles/{id}/share-link…

- GET: the car's live link (or none).
- POST: get the live link, making one the first time.
- PATCH: switch "Ask for price" on or off.
- POST …/renew: a new link; the old one stops working at once.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Optional

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.car_share import service
from app.car_share.models import CarShareLink, CatalogueLink
from app.core.errors import AuthorizationError, BadRequestError, NotFoundError
from app.core.limiter import limiter
from app.core.plan_features import has_feature
from app.db.database import get_db
from app.dependencies.subscription import require_active_subscription
from app.models.tenants import Tenant
from app.models.users import User, UserRole
from app.models.vehicles import Vehicle

router = APIRouter(prefix="/vehicles", tags=["car share links"])


class ShareLinkOut(BaseModel):
    code: str
    hide_price: bool
    created_at: datetime
    model_config = ConfigDict(from_attributes=True)


class ShareLinkUpdate(BaseModel):
    hide_price: bool


class ShareLinkState(BaseModel):
    link: Optional[ShareLinkOut] = None
    # Why the car can't be shared right now (archived, uninsured…), in plain words.
    blocked_reason: Optional[str] = None


async def _car(db: AsyncSession, user: User, vehicle_id: int) -> Vehicle:
    if user.role not in (UserRole.tenant_admin, UserRole.tenant_staff) or not user.tenant_id:
        raise AuthorizationError(title="Agency Staff Only", message="Only the agency's team can share its cars.")
    vehicle = (
        await db.execute(select(Vehicle).where(Vehicle.id == vehicle_id, Vehicle.tenant_id == user.tenant_id))
    ).scalars().first()
    if vehicle is None:
        raise NotFoundError(title="Car Not Found", message="This car doesn't exist or was removed.")
    return vehicle


async def _allowed(db: AsyncSession, tenant_id: int) -> None:
    tenant = await db.get(Tenant, tenant_id)
    if not has_feature("car_share_link", tenant_id, tenant.plan if tenant else None):
        raise AuthorizationError(
            title="Premium Feature",
            message="Share links are part of the Pro plan. Upgrade to share your cars.",
        )


async def _live(db: AsyncSession, tenant_id: int, vehicle_id: int) -> Optional[CarShareLink]:
    return (
        await db.execute(
            select(CarShareLink).where(
                CarShareLink.tenant_id == tenant_id,
                CarShareLink.vehicle_id == vehicle_id,
                CarShareLink.revoked_at.is_(None),
            )
        )
    ).scalars().first()


def _check_shareable(vehicle: Vehicle) -> None:
    reason = service.why_not_shareable(vehicle)
    if reason:
        raise BadRequestError(title="Can't Share This Car", message=reason)


async def _make(db: AsyncSession, user: User, vehicle: Vehicle, hide_price: bool = False) -> CarShareLink:
    link = CarShareLink(
        tenant_id=user.tenant_id,
        vehicle_id=vehicle.id,
        code=service.new_code(),
        hide_price=hide_price,
        created_by=user.id,
    )
    db.add(link)
    try:
        await db.commit()
    except IntegrityError:
        # Someone else made the car's link at the same moment: use theirs.
        await db.rollback()
        existing = await _live(db, user.tenant_id, vehicle.id)
        if existing is None:
            raise
        return existing
    await db.refresh(link)
    return link


@router.get("/{vehicle_id}/share-link", response_model=ShareLinkState)
@limiter.limit("120/minute")
async def get_share_link(
    request: Request, vehicle_id: int, db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_active_subscription),
):
    vehicle = await _car(db, current_user, vehicle_id)
    link = await _live(db, current_user.tenant_id, vehicle.id)
    return ShareLinkState(link=link, blocked_reason=service.why_not_shareable(vehicle))


@router.post("/{vehicle_id}/share-link", response_model=ShareLinkOut)
@limiter.limit("30/minute")
async def create_share_link(
    request: Request, vehicle_id: int, db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_active_subscription),
):
    vehicle = await _car(db, current_user, vehicle_id)
    await _allowed(db, current_user.tenant_id)
    _check_shareable(vehicle)
    return await _live(db, current_user.tenant_id, vehicle.id) or await _make(db, current_user, vehicle)


@router.patch("/{vehicle_id}/share-link", response_model=ShareLinkOut)
@limiter.limit("30/minute")
async def update_share_link(
    request: Request, vehicle_id: int, body: ShareLinkUpdate, db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_active_subscription),
):
    vehicle = await _car(db, current_user, vehicle_id)
    link = await _live(db, current_user.tenant_id, vehicle.id)
    if link is None:
        raise NotFoundError(title="No Share Link", message="This car has no share link yet.")
    link.hide_price = body.hide_price
    await db.commit()
    await db.refresh(link)
    return link


@router.post("/{vehicle_id}/share-link/renew", response_model=ShareLinkOut)
@limiter.limit("10/minute")
async def renew_share_link(
    request: Request, vehicle_id: int, db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_active_subscription),
):
    """A new link for the car. Anyone holding the old one sees "not available"."""
    vehicle = await _car(db, current_user, vehicle_id)
    await _allowed(db, current_user.tenant_id)
    _check_shareable(vehicle)
    old = await _live(db, current_user.tenant_id, vehicle.id)
    hide_price = bool(old.hide_price) if old else False
    if old is not None:
        old.revoked_at = datetime.now(timezone.utc)
        await db.commit()
    return await _make(db, current_user, vehicle, hide_price)


# ─── The agency's catalogue link: /api/v1/car-catalogue/link ─────────────────

catalogue_router = APIRouter(prefix="/car-catalogue", tags=["car share links"])


class CatalogueLinkOut(BaseModel):
    code: str
    created_at: datetime
    # How many cars the catalogue shows right now.
    cars: int = 0
    model_config = ConfigDict(from_attributes=True)


def _staff(user: User) -> None:
    if user.role not in (UserRole.tenant_admin, UserRole.tenant_staff) or not user.tenant_id:
        raise AuthorizationError(title="Agency Staff Only", message="Only the agency's team can share its cars.")


async def _live_catalogue(db: AsyncSession, tenant_id: int) -> Optional[CatalogueLink]:
    return (
        await db.execute(
            select(CatalogueLink).where(CatalogueLink.tenant_id == tenant_id, CatalogueLink.revoked_at.is_(None))
        )
    ).scalars().first()


async def _catalogue_out(db: AsyncSession, link: CatalogueLink) -> CatalogueLinkOut:
    count = len(await service.catalogue_cars(db, link.tenant_id))
    return CatalogueLinkOut(code=link.code, created_at=link.created_at, cars=count)


async def _make_catalogue(db: AsyncSession, user: User) -> CatalogueLink:
    link = CatalogueLink(tenant_id=user.tenant_id, code=service.new_code(), created_by=user.id)
    db.add(link)
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        existing = await _live_catalogue(db, user.tenant_id)
        if existing is None:
            raise
        return existing
    await db.refresh(link)
    return link


async def _allowed_catalogue(db: AsyncSession, tenant_id: int) -> None:
    tenant = await db.get(Tenant, tenant_id)
    if not has_feature("car_catalogue", tenant_id, tenant.plan if tenant else None):
        raise AuthorizationError(
            title="Premium Feature",
            message="The catalogue link is part of the Pro plan. Upgrade to share all your cars at once.",
        )


@catalogue_router.post("/link", response_model=CatalogueLinkOut)
@limiter.limit("30/minute")
async def get_or_make_catalogue_link(
    request: Request, db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_active_subscription),
):
    """The agency's catalogue link, made the first time."""
    _staff(current_user)
    await _allowed_catalogue(db, current_user.tenant_id)
    link = await _live_catalogue(db, current_user.tenant_id) or await _make_catalogue(db, current_user)
    return await _catalogue_out(db, link)


@catalogue_router.post("/link/renew", response_model=CatalogueLinkOut)
@limiter.limit("10/minute")
async def renew_catalogue_link(
    request: Request, db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_active_subscription),
):
    """A new catalogue link. Anyone holding the old one sees "no longer works"."""
    _staff(current_user)
    await _allowed_catalogue(db, current_user.tenant_id)
    old = await _live_catalogue(db, current_user.tenant_id)
    if old is not None:
        old.revoked_at = datetime.now(timezone.utc)
        await db.commit()
    return await _catalogue_out(db, await _make_catalogue(db, current_user))
