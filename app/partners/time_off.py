"""Time off: days a partner's car is kept free (personal use or a service).

Rules
- Whole local days (Africa/Nairobi), both inclusive.
- A request starts today or later, lasts at most 60 days and starts within a year.
- Only APPROVED time off blocks bookings. Every booking path calls
  ``assert_no_time_off`` (via booking_factory._assert_vehicle_free and the
  direct booking edit), so a client, quotation or agency booking can't land
  on those days.
- The agency can't approve while a live booking overlaps the dates.
"""
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import BadRequestError, ConflictError
from app.core.timeutils import PLATFORM_TZ

MAX_DAYS = 60
MAX_DAYS_AHEAD = 365
KIND_LABEL = {"personal": "personal use", "service": "a service"}


def day_label(d: date) -> str:
    return f"{d.day} {d.strftime('%b %Y')}"


def range_label(starts_on: date, ends_on: date) -> str:
    return day_label(starts_on) if starts_on == ends_on else f"{day_label(starts_on)} to {day_label(ends_on)}"


def check_request_dates(starts_on: date, ends_on: date, today: date) -> None:
    """Raise a friendly BadRequestError if the requested days break the rules."""
    if ends_on < starts_on:
        raise BadRequestError(
            title="Check the dates",
            message="The last day can't be before the first day.",
            field_errors={"ends_on": "Must be on or after the first day"},
        )
    if starts_on < today:
        raise BadRequestError(
            title="Check the dates",
            message="Time off can only start today or later.",
            field_errors={"starts_on": "Choose today or a later date"},
        )
    if (ends_on - starts_on).days + 1 > MAX_DAYS:
        raise BadRequestError(
            title="Too many days",
            message=f"Ask for at most {MAX_DAYS} days at a time.",
            field_errors={"ends_on": f"At most {MAX_DAYS} days"},
        )
    if (starts_on - today).days > MAX_DAYS_AHEAD:
        raise BadRequestError(
            title="Too far ahead",
            message="Time off can start at most a year from today.",
            field_errors={"starts_on": "Within the next year"},
        )


def _local(moment) -> datetime:
    """A datetime in local time. Plain dates mean local midnight; naive times are local."""
    if not isinstance(moment, datetime):
        moment = datetime(moment.year, moment.month, moment.day)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=PLATFORM_TZ)
    return moment.astimezone(PLATFORM_TZ)


def booking_days(pickup, ret) -> tuple[date, date]:
    """The local days a booking touches: pickup day to the day of the last moment before return."""
    first = _local(pickup).date()
    last = (_local(ret) - timedelta(microseconds=1)).date()
    return first, max(first, last)


def day_window(starts_on: date, ends_on: date) -> tuple[datetime, datetime]:
    """Time off as an instant range: local midnight of the first day to midnight after the last."""
    start = datetime(starts_on.year, starts_on.month, starts_on.day, tzinfo=PLATFORM_TZ)
    end_day = ends_on + timedelta(days=1)
    return start, datetime(end_day.year, end_day.month, end_day.day, tzinfo=PLATFORM_TZ)


async def approved_time_off_overlapping(
    db: AsyncSession, *, tenant_id: int, vehicle_id: int, first_day: date, last_day: date,
    exclude_id: Optional[int] = None,
):
    from app.partners.models import PartnerTimeOff

    stmt = select(PartnerTimeOff).where(
        PartnerTimeOff.tenant_id == tenant_id,
        PartnerTimeOff.vehicle_id == vehicle_id,
        PartnerTimeOff.status == "approved",
        PartnerTimeOff.starts_on <= last_day,
        PartnerTimeOff.ends_on >= first_day,
    )
    if exclude_id is not None:
        stmt = stmt.where(PartnerTimeOff.id != exclude_id)
    return (await db.execute(stmt.order_by(PartnerTimeOff.starts_on).limit(1))).scalar_one_or_none()


async def assert_no_time_off(
    db: AsyncSession, *, tenant_id: int, vehicle_id: int, pickup: datetime, ret: datetime, plate: str,
) -> None:
    """Refuse a booking that touches days the car's owner has off (approved only)."""
    first, last = booking_days(pickup, ret)
    clash = await approved_time_off_overlapping(
        db, tenant_id=tenant_id, vehicle_id=vehicle_id, first_day=first, last_day=last
    )
    if clash is not None:
        raise ConflictError(
            title="Car kept free by its owner",
            message=(
                f"{plate} is kept free for its owner ({KIND_LABEL.get(clash.kind, 'time off')}) "
                f"on {range_label(clash.starts_on, clash.ends_on)}. Choose another car or other dates."
            ),
        )


async def clashing_booking_number(
    db: AsyncSession, *, tenant_id: int, vehicle_id: int, starts_on: date, ends_on: date,
) -> Optional[str]:
    """A live booking on the car during these days, if any (agency sessions only)."""
    from sqlalchemy import and_, func

    from app.models.bookings import Booking, BookingStatus

    from app.core.db_locks import hold_car

    # Approving days off and saving a booking wait for each other.
    await hold_car(db, vehicle_id)
    window_start, window_end = day_window(starts_on, ends_on)
    row = (
        await db.execute(
            select(Booking.booking_number).where(
                Booking.tenant_id == tenant_id,
                Booking.vehicle_id == vehicle_id,
                Booking.is_archived == False,  # noqa: E712
                Booking.status.in_([BookingStatus.pending, BookingStatus.confirmed, BookingStatus.active]),
                and_(
                    func.coalesce(Booking.pickup_at, Booking.start_date) < window_end,
                    func.coalesce(Booking.scheduled_return_at, Booking.end_date) > window_start,
                ),
            ).limit(1)
        )
    ).first()
    return row[0] if row else None


async def personal_prices(db: AsyncSession, tenant_id: int, partner_id: int, vehicle_ids: set[int]) -> dict[int, Decimal]:
    """Per car, what one personal-use day costs the partner. Only monthly-rate cars
    cost anything: a daily-rate car simply earns nothing on days it doesn't work."""
    from app.partners.models import PartnerVehicleAssignment
    from app.partners.monthly import personal_day_price

    if not vehicle_ids:
        return {}
    rows = (
        await db.execute(
            select(PartnerVehicleAssignment).where(
                PartnerVehicleAssignment.tenant_id == tenant_id,
                PartnerVehicleAssignment.partner_id == partner_id,
                PartnerVehicleAssignment.vehicle_id.in_(vehicle_ids),
                PartnerVehicleAssignment.unassigned_at.is_(None),
                PartnerVehicleAssignment.rate_type == "monthly",
            )
        )
    ).scalars().all()
    return {a.vehicle_id: personal_day_price(a.daily_rate, a.personal_rate) for a in rows}


def personal_cost(kind: str, days: int, price) -> Optional[Decimal]:
    """What a time-off request costs the partner, or None when it costs nothing."""
    if kind != "personal" or price is None:
        return None
    return price * days
