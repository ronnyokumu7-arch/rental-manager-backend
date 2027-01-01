"""Share links for single cars: the rules and what a visitor may see.

Rules (user, 2027-01-01):
- A paid-plan feature (car_share_link); everyone has it during the launch promotion.
- One live link per car. "New link" revokes the old one; the old page stops at once.
- The page shows the car's photos, details and prices, partner cars included
  (no plate is shown, and agencies mostly use stock or designed photos). An
  agency can switch a car to "Ask for price" instead.
- A car can be shared while it is active (available, out on a trip or in the
  garage), not archived and insured: the same rule as the agency website,
  without the website switch, body type or seats (sharing is its own choice).
- Never shown: plate, VIN, owner or partner, past clients, internal numbers.
"""
from __future__ import annotations

import re
import secrets
from datetime import datetime, timezone
from decimal import Decimal
from typing import Optional

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.car_share.models import CarShareLink, CatalogueLink
from app.core.errors import GoneError
from app.core.plan_features import has_feature
from app.db.database import set_public_rls_context, set_rls_context
from app.models.tenant_profile import TenantProfile
from app.models.tenants import Tenant
from app.models.vehicle_photo import MAX_VEHICLE_PHOTOS, VehiclePhoto
from app.models.vehicles import Vehicle
from app.website.service import LISTED_STATUSES

CODE_PATTERN = re.compile(r"^[A-Za-z0-9_-]{12,32}$")

GONE_TITLE = "Car Not Available"
GONE_MESSAGE = "The agency has taken this link down, or the car is no longer on offer. Contact them for other cars."


def new_code() -> str:
    """16 random URL-safe characters (96 bits): unguessable, short enough to share."""
    return secrets.token_urlsafe(12)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(moment: Optional[datetime]) -> Optional[datetime]:
    if moment is None:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def why_not_shareable(vehicle: Vehicle, now: Optional[datetime] = None) -> Optional[str]:
    """None when the car may be shared; otherwise the reason, in the agency's words."""
    now = now or _now()
    if vehicle.is_archived:
        return "This car is archived."
    if vehicle.status not in LISTED_STATUSES:
        return "Only active cars can be shared. Activate this car first."
    insured_until = _aware(vehicle.insurance_expiry)
    if insured_until is None or insured_until <= now:
        return "This car's insurance has expired or isn't on file. Update it before sharing."
    return None


def _money(value) -> Optional[int]:
    if value is None:
        return None
    amount = int(Decimal(value).quantize(Decimal("1")))
    return amount if amount > 0 else None


def _gone() -> GoneError:
    return GoneError(title=GONE_TITLE, message=GONE_MESSAGE)


async def open_link(db: AsyncSession, code: str) -> tuple[CarShareLink, Vehicle, Tenant]:
    """The live link for this code, its car and agency, or GoneError.

    The look-up runs under a narrow row setting that can read only the link whose
    code matches; the session is then held to that one agency, never system mode.
    """
    if not CODE_PATTERN.match(code or ""):
        raise _gone()
    await set_public_rls_context(db, code)
    link = (
        await db.execute(select(CarShareLink).where(CarShareLink.code == code, CarShareLink.revoked_at.is_(None)))
    ).scalars().first()
    if link is None:
        raise _gone()
    tenant_id = link.tenant_id
    await set_rls_context(db, tenant_id=tenant_id)

    tenant = (await db.execute(select(Tenant).where(Tenant.id == tenant_id))).scalars().first()
    if tenant is None or not tenant.is_active or tenant.is_archived:
        raise _gone()
    if not has_feature("car_share_link", tenant_id, tenant.plan):
        raise _gone()
    vehicle = (
        await db.execute(select(Vehicle).where(Vehicle.id == link.vehicle_id, Vehicle.tenant_id == tenant_id))
    ).scalars().first()
    if vehicle is None or why_not_shareable(vehicle):
        raise _gone()
    return link, vehicle, tenant


async def photo_urls(db: AsyncSession, tenant_id: int, vehicle_id: int) -> list[str]:
    """The car's stored photo addresses, cover first (at most MAX_VEHICLE_PHOTOS)."""
    rows = await db.execute(
        select(VehiclePhoto.url)
        .where(VehiclePhoto.tenant_id == tenant_id, VehiclePhoto.vehicle_id == vehicle_id)
        .order_by(VehiclePhoto.position, VehiclePhoto.id)
        .limit(MAX_VEHICLE_PHOTOS)
    )
    return list(rows.scalars().all())


def car_label(vehicle: Vehicle) -> str:
    """How the car is named on the page and in the request staff get."""
    return f"{vehicle.make.strip()} {vehicle.model.strip()} {vehicle.year}"


async def agency_block(db: AsyncSession, tenant: Tenant) -> dict:
    """The agency as a visitor sees it: its name, logo and phone."""
    profile = (
        await db.execute(select(TenantProfile).where(TenantProfile.tenant_id == tenant.id))
    ).scalars().first()
    return {
        "name": (profile.company_name if profile and profile.company_name else tenant.name),
        "logo_url": profile.logo_url if profile else None,
        "phone": (profile.phone if profile and profile.phone else tenant.phone_number),
    }


async def public_view(db: AsyncSession, link: CarShareLink, vehicle: Vehicle, tenant: Tenant) -> dict:
    """Everything the public page shows. No plate, VIN, owner, clients or internal numbers."""
    agency = await agency_block(db, tenant)
    photos = await photo_urls(db, tenant.id, vehicle.id)
    daily = _money(vehicle.daily_rate)
    ask = bool(link.hide_price) or daily is None
    return {
        "agency": agency,
        "car": {
            "make": vehicle.make.strip(),
            "model": vehicle.model.strip(),
            "year": vehicle.year,
            "body_type": vehicle.body_type,
            "seats": vehicle.seats,
            "transmission": vehicle.transmission,
            "fuel_type": vehicle.fuel_type,
            "features": sorted({f.strip() for f in (vehicle.features or []) if isinstance(f, str) and f.strip()}),
            "airport_transfer": bool(vehicle.supports_airport_transfer),
            "with_driver": _money(vehicle.chauffeur_daily_rate) is not None,
        },
        "ask_for_price": ask,
        "prices": None
        if ask
        else {
            "daily_rate": daily,
            "monthly_rate": _money(vehicle.monthly_rate),
            "chauffeur_daily_rate": _money(vehicle.chauffeur_daily_rate),
            "deposit": _money(vehicle.deposit_amount),
        },
        # Photos are fetched by their place in the list: /share/cars/{code}/photos/{1..n}.
        "photo_count": len(photos),
    }


# ─── The catalogue: every car the agency may share ────────────────────────────

async def open_catalogue(db: AsyncSession, code: str) -> tuple[CatalogueLink, Tenant]:
    """The live catalogue link for this code and its agency, or GoneError. Same narrow look-up as open_link."""
    if not CODE_PATTERN.match(code or ""):
        raise _gone_catalogue()
    await set_public_rls_context(db, code)
    link = (
        await db.execute(select(CatalogueLink).where(CatalogueLink.code == code, CatalogueLink.revoked_at.is_(None)))
    ).scalars().first()
    if link is None:
        raise _gone_catalogue()
    tenant_id = link.tenant_id
    await set_rls_context(db, tenant_id=tenant_id)
    tenant = (await db.execute(select(Tenant).where(Tenant.id == tenant_id))).scalars().first()
    if tenant is None or not tenant.is_active or tenant.is_archived:
        raise _gone_catalogue()
    if not has_feature("car_catalogue", tenant_id, tenant.plan):
        raise _gone_catalogue()
    return link, tenant


def _gone_catalogue() -> GoneError:
    return GoneError(
        title="Catalogue Not Available",
        message="This catalogue link no longer works. Ask the agency for a new one.",
    )


async def catalogue_cars(db: AsyncSession, tenant_id: int) -> list[Vehicle]:
    """Cars in the catalogue: every car that may be shared and is switched on for the website."""
    now = _now()
    rows = await db.execute(
        select(Vehicle)
        .where(
            Vehicle.tenant_id == tenant_id,
            Vehicle.is_archived == False,  # noqa: E712
            Vehicle.show_on_website == True,  # noqa: E712
            Vehicle.status.in_(LISTED_STATUSES),
            Vehicle.insurance_expiry.is_not(None),
            Vehicle.insurance_expiry > now,
        )
        .order_by(Vehicle.make, Vehicle.model, Vehicle.year.desc(), Vehicle.id)
    )
    return [v for v in rows.scalars().all() if why_not_shareable(v, now) is None]


async def car_links_for(db: AsyncSession, tenant_id: int, cars: list[Vehicle]) -> dict[int, CarShareLink]:
    """Each car's live share link, made for the cars that don't have one yet.

    A catalogue card opens the car's own page, so every car in it needs a link.
    Runs inside the agency's own session (row security holds it to that agency).
    """
    if not cars:
        return {}
    ids = [c.id for c in cars]
    rows = await db.execute(
        select(CarShareLink).where(
            CarShareLink.tenant_id == tenant_id,
            CarShareLink.vehicle_id.in_(ids),
            CarShareLink.revoked_at.is_(None),
        )
    )
    links = {link.vehicle_id: link for link in rows.scalars().all()}
    missing = [c for c in cars if c.id not in links]
    if missing:
        for car in missing:
            link = CarShareLink(tenant_id=tenant_id, vehicle_id=car.id, code=new_code())
            db.add(link)
            links[car.id] = link
        try:
            await db.commit()
        except Exception:
            # Someone made one of these links at the same moment: read them all again.
            await db.rollback()
            await set_rls_context(db, tenant_id=tenant_id)
            rows = await db.execute(
                select(CarShareLink).where(
                    CarShareLink.tenant_id == tenant_id,
                    CarShareLink.vehicle_id.in_(ids),
                    CarShareLink.revoked_at.is_(None),
                )
            )
            links = {link.vehicle_id: link for link in rows.scalars().all()}
    return links


async def _photo_counts(db: AsyncSession, tenant_id: int, ids: list[int]) -> dict[int, int]:
    if not ids:
        return {}
    rows = await db.execute(
        select(VehiclePhoto.vehicle_id, func.count(VehiclePhoto.id))
        .where(VehiclePhoto.tenant_id == tenant_id, VehiclePhoto.vehicle_id.in_(ids))
        .group_by(VehiclePhoto.vehicle_id)
    )
    return {vid: min(int(n), MAX_VEHICLE_PHOTOS) for vid, n in rows.all()}


async def catalogue_cover_urls(db: AsyncSession, tenant: Tenant, limit: int = 3) -> list[str]:
    """Cover photos of the first `limit` catalogue cars that have one, in catalogue order."""
    cars = await catalogue_cars(db, tenant.id)
    ids = [c.id for c in cars]
    if not ids:
        return []
    rows = await db.execute(
        select(VehiclePhoto.vehicle_id, VehiclePhoto.url)
        .where(VehiclePhoto.tenant_id == tenant.id, VehiclePhoto.vehicle_id.in_(ids))
        .order_by(VehiclePhoto.vehicle_id, VehiclePhoto.position, VehiclePhoto.id)
    )
    covers: dict[int, str] = {}
    for vehicle_id, url in rows.all():
        covers.setdefault(vehicle_id, url)
    return [covers[i] for i in ids if i in covers][:limit]


def catalogue_card(vehicle: Vehicle, link: CarShareLink, photos: int) -> dict:
    """One car in the catalogue. Its `code` opens the car's own page (/car/{code})."""
    daily = _money(vehicle.daily_rate)
    ask = bool(link.hide_price) or daily is None
    return {
        "code": link.code,
        "make": vehicle.make.strip(),
        "model": vehicle.model.strip(),
        "year": vehicle.year,
        "body_type": vehicle.body_type,
        "seats": vehicle.seats,
        "transmission": vehicle.transmission,
        "ask_for_price": ask,
        "daily_rate": None if ask else daily,
        "photo_count": photos,
    }


async def public_catalogue(db: AsyncSession, tenant: Tenant) -> dict:
    """The catalogue page: the agency and one card per car. No plate, VIN, owner or internal numbers."""
    cars = await catalogue_cars(db, tenant.id)
    links = await car_links_for(db, tenant.id, cars)
    counts = await _photo_counts(db, tenant.id, [c.id for c in cars])
    return {
        "agency": await agency_block(db, tenant),
        "cars": [catalogue_card(c, links[c.id], counts.get(c.id, 0)) for c in cars if c.id in links],
    }
