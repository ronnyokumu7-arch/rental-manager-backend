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

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.car_share.models import CarShareLink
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


async def public_view(db: AsyncSession, link: CarShareLink, vehicle: Vehicle, tenant: Tenant) -> dict:
    """Everything the public page shows. No plate, VIN, owner, clients or internal numbers."""
    profile = (
        await db.execute(select(TenantProfile).where(TenantProfile.tenant_id == tenant.id))
    ).scalars().first()
    photos = await photo_urls(db, tenant.id, vehicle.id)
    daily = _money(vehicle.daily_rate)
    ask = bool(link.hide_price) or daily is None
    return {
        "agency": {
            "name": (profile.company_name if profile and profile.company_name else tenant.name),
            "logo_url": profile.logo_url if profile else None,
            "phone": (profile.phone if profile and profile.phone else tenant.phone_number),
        },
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
