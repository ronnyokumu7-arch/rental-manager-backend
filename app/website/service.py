"""What an agency's website may show: listed cars, grouped, and when they are free.

Rules (user, 2026-12-29):
- A car is LISTED when it is switched on for the website, not archived, active
  (available, rented or in maintenance), has a body type, seats and a daily
  rate, and its insurance has not expired. Expired or missing insurance hides it.
- Cars are grouped by make + model + seats: one card per group, with a count.
  A 5-seat and a 7-seat Prado are two groups.
- A listed car is FREE for a pickup→return window when it is not in
  maintenance, stays insured until the return, has no live booking (pending,
  confirmed, active) overlapping the window, and its owner has no approved time
  off on those days. The same rule the app uses to refuse a double booking
  (booking_factory._assert_vehicle_free).

Nothing here returns a plate, VIN, owner, internal id or agency id.
"""
from __future__ import annotations

import math
import re
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Iterable, Optional

from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.timeutils import LATE_CAR_HOLD
from app.models.bookings import Booking, BookingStatus
from app.models.vehicle_photo import MAX_VEHICLE_PHOTOS, VehiclePhoto
from app.models.vehicles import Vehicle, VehicleStatus
from app.services.car_hold import holds_car
from app.partners.time_off import booking_days, day_window

LIVE_STATUSES = (BookingStatus.pending, BookingStatus.confirmed, BookingStatus.active)
LISTED_STATUSES = (VehicleStatus.available, VehicleStatus.rented, VehicleStatus.maintenance)
# How far ahead "free from" is looked for when a group is fully booked.
NEXT_FREE_HORIZON_DAYS = 90


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


def group_key(make: str, model: str, seats: int) -> str:
    """Stable public key of a group, e.g. "toyota-prado-7-seats"."""
    return f"{_slug(make)}-{_slug(model)}-{int(seats)}-seats"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _money(value) -> Optional[int]:
    if value is None:
        return None
    return int(Decimal(value).quantize(Decimal("1")))


async def listed_cars(db: AsyncSession, tenant_id: int) -> list[Vehicle]:
    now = _now()
    rows = await db.execute(
        select(Vehicle).where(
            Vehicle.tenant_id == tenant_id,
            Vehicle.is_archived == False,  # noqa: E712
            Vehicle.show_on_website == True,  # noqa: E712
            Vehicle.status.in_(LISTED_STATUSES),
            Vehicle.body_type.is_not(None),
            Vehicle.seats.is_not(None),
            Vehicle.daily_rate > 0,
            Vehicle.insurance_expiry.is_not(None),
            Vehicle.insurance_expiry > now,
        )
    )
    return list(rows.scalars().all())


async def _photos(db: AsyncSession, tenant_id: int, car_ids: list[int]) -> dict[int, list[int]]:
    if not car_ids:
        return {}
    rows = await db.execute(
        select(VehiclePhoto.vehicle_id, VehiclePhoto.id)
        .where(VehiclePhoto.tenant_id == tenant_id, VehiclePhoto.vehicle_id.in_(car_ids))
        .order_by(VehiclePhoto.vehicle_id, VehiclePhoto.position, VehiclePhoto.id)
    )
    out: dict[int, list[int]] = defaultdict(list)
    for vehicle_id, photo_id in rows.all():
        out[vehicle_id].append(photo_id)
    return out


@dataclass
class Group:
    key: str
    make: str
    model: str
    seats: int
    cars: list[Vehicle] = field(default_factory=list)


def group_cars(cars: Iterable[Vehicle]) -> list[Group]:
    groups: dict[str, Group] = {}
    for car in cars:
        key = group_key(car.make, car.model, car.seats)
        if key not in groups:
            groups[key] = Group(key=key, make=car.make.strip(), model=car.model.strip(), seats=int(car.seats))
        groups[key].cars.append(car)
    return sorted(groups.values(), key=lambda g: (g.make.lower(), g.model.lower(), g.seats))


def _distinct(values) -> list:
    return sorted({v for v in values if v})


def _group_summary(group: Group, photos: dict[int, list[int]]) -> dict:
    cars = group.cars
    newest = max(cars, key=lambda c: (c.year, bool(photos.get(c.id)), -c.id))
    # Cover: the newest car with photos; then the rest of its photos.
    with_photos = sorted((c for c in cars if photos.get(c.id)), key=lambda c: (-c.year, c.id))
    photo_ids = photos.get(with_photos[0].id, []) if with_photos else []
    features = sorted({f.strip() for c in cars for f in (c.features or []) if isinstance(f, str) and f.strip()})
    monthly = [c.monthly_rate for c in cars if c.monthly_rate]
    chauffeur = [c.chauffeur_daily_rate for c in cars if c.chauffeur_daily_rate]
    return {
        "key": group.key,
        "make": group.make,
        "model": group.model,
        "seats": group.seats,
        "body_type": newest.body_type,
        "body_types": _distinct(c.body_type for c in cars),
        "year_from": min(c.year for c in cars),
        "year_to": max(c.year for c in cars),
        "transmissions": _distinct(c.transmission for c in cars),
        "fuel_types": _distinct(c.fuel_type for c in cars),
        "units": len(cars),
        "daily_rate_from": _money(min(c.daily_rate for c in cars)),
        "monthly_rate_from": _money(min(monthly)) if monthly else None,
        "chauffeur_daily_rate_from": _money(min(chauffeur)) if chauffeur else None,
        "deposit_from": _money(min(c.deposit_amount or 0 for c in cars)),
        "airport_transfer": any(c.supports_airport_transfer for c in cars),
        "features": features,
        "photo_ids": photo_ids[:MAX_VEHICLE_PHOTOS],  # the cover first
    }


async def fleet(db: AsyncSession, tenant_id: int) -> dict:
    cars = await listed_cars(db, tenant_id)
    photos = await _photos(db, tenant_id, [c.id for c in cars])
    groups = [_group_summary(g, photos) for g in group_cars(cars)]
    return {
        "total_cars": len(cars),
        "groups": groups,
        "updated_at": _now().isoformat(),
    }


# ─── Availability ─────────────────────────────────────────────────────────────

async def _busy_windows(
    db: AsyncSession, tenant_id: int, car_ids: list[int], start: datetime, end: datetime,
) -> dict[int, list[tuple[datetime, datetime]]]:
    """Every booking and approved owner time off touching [start, end), per car."""
    busy: dict[int, list[tuple[datetime, datetime]]] = defaultdict(list)
    if not car_ids:
        return busy
    b_start = func.coalesce(Booking.pickup_at, Booking.start_date)
    b_end = func.coalesce(Booking.scheduled_return_at, Booking.end_date)
    rows = await db.execute(
        select(Booking.vehicle_id, b_start, b_end, Booking.status).where(
            Booking.tenant_id == tenant_id,
            Booking.vehicle_id.in_(car_ids),
            holds_car(_now()),
            Booking.is_archived == False,  # noqa: E712
            b_start < end,
            or_(b_end > start, Booking.status == BookingStatus.active),
        )
    )
    still_out = _now() + LATE_CAR_HOLD
    for vehicle_id, s, e, status in rows.all():
        # A late car is still out, whatever its agreed return said.
        until = max(_aware(e), still_out) if status == BookingStatus.active else _aware(e)
        if until > start:
            busy[vehicle_id].append((_aware(s), until))

    from app.partners.models import PartnerTimeOff

    first, last = booking_days(start, end)
    rows = await db.execute(
        select(PartnerTimeOff.vehicle_id, PartnerTimeOff.starts_on, PartnerTimeOff.ends_on).where(
            PartnerTimeOff.tenant_id == tenant_id,
            PartnerTimeOff.vehicle_id.in_(car_ids),
            PartnerTimeOff.status == "approved",
            PartnerTimeOff.starts_on <= last,
            PartnerTimeOff.ends_on >= first,
        )
    )
    for vehicle_id, starts_on, ends_on in rows.all():
        busy[vehicle_id].append(day_window(starts_on, ends_on))
    return busy


def _aware(moment) -> datetime:
    """Booking dates may be plain dates (old rows) or naive datetimes: make them comparable."""
    if isinstance(moment, datetime):
        return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)
    if isinstance(moment, date):
        # Same meaning booking_days gives a plain date: local midnight.
        return day_window(moment, moment)[0]
    raise TypeError(moment)


def _overlaps(windows, start: datetime, end: datetime) -> bool:
    return any(s < end and e > start for s, e in windows)


def _earliest_free(
    windows: list[tuple[datetime, datetime]], after: datetime, length: timedelta, insured_until: datetime,
) -> Optional[datetime]:
    """First moment >= after when the car is free for `length`, or None (not within the horizon / insurance)."""
    candidate = after
    for s, e in sorted(windows):
        if e <= candidate:
            continue
        if s >= candidate + length:
            break
        candidate = max(candidate, e)
    if candidate + length > insured_until:
        return None
    return candidate


def hire_days(pickup: datetime, ret: datetime) -> int:
    """Charged days: every started 24 hours, at least one."""
    return max(1, math.ceil((ret - pickup).total_seconds() / 86400))


async def availability(db: AsyncSession, tenant_id: int, pickup: datetime, ret: datetime) -> dict:
    cars = await listed_cars(db, tenant_id)
    ids = [c.id for c in cars]
    horizon_end = ret + timedelta(days=NEXT_FREE_HORIZON_DAYS)
    busy = await _busy_windows(db, tenant_id, ids, pickup, horizon_end)
    length = ret - pickup
    days = hire_days(pickup, ret)

    out = []
    for group in group_cars(cars):
        free_cars = []
        next_free: Optional[datetime] = None
        for car in group.cars:
            if car.status == VehicleStatus.maintenance:
                continue
            insured_until = _aware(car.insurance_expiry)
            if insured_until >= ret and not _overlaps(busy.get(car.id, []), pickup, ret):
                free_cars.append(car)
                continue
            limit = min(insured_until, horizon_end + length)
            when = _earliest_free(busy.get(car.id, []), pickup, length, limit)
            if when is not None and (next_free is None or when < next_free):
                next_free = when
        available = len(free_cars)
        cheapest = min((c.daily_rate for c in free_cars), default=None)
        out.append({
            "key": group.key,
            "units": len(group.cars),
            "available": available,
            # available: 2+ free · last_one: exactly one free · fully_booked: none free
            "state": "fully_booked" if available == 0 else ("last_one" if available == 1 else "available"),
            "daily_rate": _money(cheapest),
            "total": _money(cheapest * days) if cheapest is not None else None,
            "next_free_at": next_free.isoformat() if (available == 0 and next_free) else None,
        })
    return {
        "pickup_at": pickup.isoformat(),
        "return_at": ret.isoformat(),
        "days": days,
        "available_cars": sum(g["available"] for g in out),
        "groups": out,
    }


async def photo_for_site(db: AsyncSession, tenant_id: int, photo_id: int) -> Optional[VehiclePhoto]:
    """A photo, only if its car is currently listed on the website."""
    photo = (await db.execute(
        select(VehiclePhoto).where(VehiclePhoto.id == photo_id, VehiclePhoto.tenant_id == tenant_id)
    )).scalars().first()
    if photo is None:
        return None
    listed = {c.id for c in await listed_cars(db, tenant_id)}
    return photo if photo.vehicle_id in listed else None
