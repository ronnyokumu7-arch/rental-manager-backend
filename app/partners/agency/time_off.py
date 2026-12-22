"""Agency admins answering a partner's time-off requests.

Approved time off blocks every booking path (see app.partners.time_off).
Approving refuses while a live booking overlaps the days. Approving a service
request also creates a maintenance task for that date, in the same save.
"""
from decimal import Decimal
from datetime import date, datetime, time, timedelta
from typing import Literal, Optional

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import BadRequestError, ConflictError, NotFoundError
from app.core.timeutils import PLATFORM_TZ
from app.db.database import get_db
from app.models.task import Task, TaskCategory, TaskPriority, TaskStatus
from app.models.users import User
from app.models.vehicles import Vehicle
from app.partners.agency.deps import require_partner_admin
from app.partners.agency.lookups import get_partner, local_today
from app.partners.models import PartnerNotification, PartnerTimeOff
from app.partners.portal.wording import car_name
from app.partners.security import utcnow
from app.partners.time_off import KIND_LABEL, clashing_booking_number, range_label
from app.services.activity_logs.service import ActivityLogService
from app.partners.time_off import personal_cost, personal_prices

router = APIRouter(prefix="/partners")


class TimeOffOut(BaseModel):
    id: int
    vehicle_id: int
    plate_number: Optional[str]
    car_name: Optional[str]
    kind: Literal["personal", "service"]
    starts_on: date
    ends_on: date
    days: int
    partner_note: Optional[str]
    status: Literal["pending", "approved", "declined", "cancelled"]
    agency_note: Optional[str]
    decided_at: Optional[datetime]
    created_at: datetime
    # Pending requests only: a live booking on those days, which blocks approval.
    clashing_booking: Optional[str] = None
    # Personal use of a monthly-rate car: what these days cost the partner.
    cost: Optional[Decimal] = None


class ApproveIn(BaseModel):
    model_config = {"extra": "forbid"}
    note: Optional[str] = Field(default=None, max_length=500)


class NoteIn(BaseModel):
    model_config = {"extra": "forbid"}
    note: str = Field(min_length=3, max_length=500)


def _clean(note: Optional[str]) -> Optional[str]:
    return " ".join((note or "").split()) or None


async def _cars(db: AsyncSession, tenant_id: int, ids: set[int]) -> dict[int, Vehicle]:
    if not ids:
        return {}
    rows = (await db.execute(select(Vehicle).where(Vehicle.tenant_id == tenant_id, Vehicle.id.in_(ids)))).scalars()
    return {v.id: v for v in rows}


async def _out(db: AsyncSession, tenant_id: int, row: PartnerTimeOff, car: Optional[Vehicle]) -> TimeOffOut:
    clash = None
    if row.status == "pending":
        clash = await clashing_booking_number(
            db, tenant_id=tenant_id, vehicle_id=row.vehicle_id, starts_on=row.starts_on, ends_on=row.ends_on
        )
    days = (row.ends_on - row.starts_on).days + 1
    prices = await personal_prices(db, tenant_id, row.partner_id, {row.vehicle_id})
    return TimeOffOut(
        cost=personal_cost(row.kind, days, prices.get(row.vehicle_id)),
        id=row.id,
        vehicle_id=row.vehicle_id,
        plate_number=car.plate_number if car else None,
        car_name=car_name(car.make, car.model, car.year) if car else None,
        kind=row.kind,
        starts_on=row.starts_on,
        ends_on=row.ends_on,
        days=(row.ends_on - row.starts_on).days + 1,
        partner_note=row.partner_note,
        status=row.status,
        agency_note=row.agency_note,
        decided_at=row.decided_at,
        created_at=row.created_at,
        clashing_booking=clash,
    )


async def _request(db: AsyncSession, tenant_id: int, partner_id: int, time_off_id: int) -> PartnerTimeOff:
    row = (
        await db.execute(
            select(PartnerTimeOff).where(
                PartnerTimeOff.id == time_off_id,
                PartnerTimeOff.tenant_id == tenant_id,
                PartnerTimeOff.partner_id == partner_id,
            ).with_for_update()
        )
    ).scalar_one_or_none()
    if row is None:
        raise NotFoundError(title="Request not found", message="This time-off request doesn't exist.")
    return row


async def _decide(
    db: AsyncSession, user: User, row: PartnerTimeOff, status: str, note: Optional[str],
    title: str, message: str, action: str,
) -> None:
    row.status = status
    row.agency_note = note
    row.decided_at = utcnow()
    row.decided_by = user.id
    db.add(PartnerNotification(
        tenant_id=row.tenant_id,
        partner_id=row.partner_id,
        type="time_off",
        title=title,
        message=message,
        action_url=f"/partner/cars/{row.vehicle_id}",
    ))
    await ActivityLogService.log(
        db=db,
        tenant_id=user.tenant_id,
        user_id=user.id,
        action=action,
        label=title,
        target_type="partner",
        target_id=row.partner_id,
        details={"time_off_id": row.id, "vehicle_id": row.vehicle_id,
                 "starts_on": str(row.starts_on), "ends_on": str(row.ends_on)},
        priority=3,
    )


@router.get("/{partner_id}/time-off", response_model=list[TimeOffOut])
async def list_time_off(
    partner_id: int,
    user: User = Depends(require_partner_admin),
    db: AsyncSession = Depends(get_db),
):
    await get_partner(db, user.tenant_id, partner_id)
    rows = (
        await db.execute(
            select(PartnerTimeOff)
            .where(PartnerTimeOff.tenant_id == user.tenant_id, PartnerTimeOff.partner_id == partner_id)
            .order_by(PartnerTimeOff.starts_on.desc(), PartnerTimeOff.id.desc())
            .limit(100)
        )
    ).scalars().all()
    cars = await _cars(db, user.tenant_id, {r.vehicle_id for r in rows})
    return [await _out(db, user.tenant_id, r, cars.get(r.vehicle_id)) for r in rows]


@router.post("/{partner_id}/time-off/{time_off_id}/approve", response_model=TimeOffOut)
async def approve_time_off(
    partner_id: int,
    time_off_id: int,
    payload: ApproveIn,
    user: User = Depends(require_partner_admin),
    db: AsyncSession = Depends(get_db),
):
    partner = await get_partner(db, user.tenant_id, partner_id)
    row = await _request(db, user.tenant_id, partner_id, time_off_id)
    if row.status != "pending":
        raise BadRequestError(title="Already answered", message="This request has already been answered.")
    if row.ends_on < local_today(utcnow()):
        raise BadRequestError(title="Dates have passed", message="These days are already over. Decline it instead.")

    car = (
        await db.execute(
            select(Vehicle).where(Vehicle.id == row.vehicle_id, Vehicle.tenant_id == user.tenant_id).with_for_update()
        )
    ).scalar_one_or_none()
    if car is None or car.partner_id != partner_id:
        raise BadRequestError(
            title="Car no longer theirs",
            message="This car is no longer with this partner. Decline the request instead.",
        )
    clash = await clashing_booking_number(
        db, tenant_id=user.tenant_id, vehicle_id=row.vehicle_id, starts_on=row.starts_on, ends_on=row.ends_on
    )
    if clash:
        raise ConflictError(
            title="Car is booked",
            message=f"Booking {clash} uses {car.plate_number} on some of these days. Move it, or decline the request.",
        )

    days = range_label(row.starts_on, row.ends_on)
    note = _clean(payload.note)
    await _decide(
        db, user, row, "approved", note,
        title=f"Time off approved for {car.plate_number}",
        message=f"{car.plate_number} is kept free for {KIND_LABEL[row.kind]} on {days}." + (f" {note}" if note else ""),
        action="partner_time_off_approved",
    )
    if row.kind == "service":
        db.add(Task(
            tenant_id=user.tenant_id,
            user_id=user.id,
            title=f"Service {car.plate_number} for its owner",
            description=(
                f"{partner.full_name} asked for {car.plate_number} to be serviced on {days}. "
                "The car is kept free from bookings on these days."
                + (f" Owner's note: {row.partner_note}" if row.partner_note else "")
            ),
            category=TaskCategory.maintenance,
            status=TaskStatus.pending,
            priority=TaskPriority.medium,
            due_date=datetime.combine(row.starts_on, time(9, 0), tzinfo=PLATFORM_TZ),
            is_system_generated=False,
            target_type="vehicle",
            target_id=car.id,
        ))
    await db.commit()
    await db.refresh(row)
    return await _out(db, user.tenant_id, row, car)


@router.post("/{partner_id}/time-off/{time_off_id}/decline", response_model=TimeOffOut)
async def decline_time_off(
    partner_id: int,
    time_off_id: int,
    payload: NoteIn,
    user: User = Depends(require_partner_admin),
    db: AsyncSession = Depends(get_db),
):
    await get_partner(db, user.tenant_id, partner_id)
    row = await _request(db, user.tenant_id, partner_id, time_off_id)
    if row.status != "pending":
        raise BadRequestError(title="Already answered", message="This request has already been answered.")
    cars = await _cars(db, user.tenant_id, {row.vehicle_id})
    plate = cars[row.vehicle_id].plate_number if row.vehicle_id in cars else "your car"
    note = _clean(payload.note)
    await _decide(
        db, user, row, "declined", note,
        title=f"Time off declined for {plate}",
        message=f"Your agency declined time off for {plate} on {range_label(row.starts_on, row.ends_on)}: {note}",
        action="partner_time_off_declined",
    )
    await db.commit()
    await db.refresh(row)
    return await _out(db, user.tenant_id, row, cars.get(row.vehicle_id))


@router.post("/{partner_id}/time-off/{time_off_id}/cancel", response_model=TimeOffOut)
async def cancel_approved_time_off(
    partner_id: int,
    time_off_id: int,
    payload: NoteIn,
    user: User = Depends(require_partner_admin),
    db: AsyncSession = Depends(get_db),
):
    """Release approved days, e.g. when plans change. The car can be booked again.

    Time off already under way is ended early instead: the days before today
    stay approved (a personal day the partner already had is still charged on a
    monthly rate), and the car is free from today."""
    await get_partner(db, user.tenant_id, partner_id)
    row = await _request(db, user.tenant_id, partner_id, time_off_id)
    if row.status != "approved":
        raise BadRequestError(title="Not approved", message="Only approved time off can be cancelled here.")
    today = local_today(utcnow())
    if row.ends_on < today:
        raise BadRequestError(title="Dates have passed", message="These days are already over.")
    cars = await _cars(db, user.tenant_id, {row.vehicle_id})
    plate = cars[row.vehicle_id].plate_number if row.vehicle_id in cars else "your car"
    note = _clean(payload.note)
    if row.starts_on < today:
        original = range_label(row.starts_on, row.ends_on)
        row.ends_on = today - timedelta(days=1)
        row.agency_note = note
        row.decided_at, row.decided_by = utcnow(), user.id
        title = f"Time off ended early for {plate}"
        db.add(PartnerNotification(
            tenant_id=row.tenant_id, partner_id=row.partner_id, type="time_off", title=title,
            message=f"Your agency ended the time off for {plate} ({original}) early: {note} "
            f"The days up to {row.ends_on:%d %b %Y} still count as time off; from today the car is back with the agency.",
            action_url=f"/partner/cars/{row.vehicle_id}",
        ))
        await ActivityLogService.log(
            db=db, tenant_id=user.tenant_id, user_id=user.id, action="partner_time_off_ended_early", label=title,
            target_type="partner", target_id=row.partner_id,
            details={"time_off_id": row.id, "vehicle_id": row.vehicle_id, "starts_on": str(row.starts_on),
                     "ends_on": str(row.ends_on), "was": original},
            priority=3,
        )
        await db.commit()
        await db.refresh(row)
        return await _out(db, user.tenant_id, row, cars.get(row.vehicle_id))
    await _decide(
        db, user, row, "cancelled", note,
        title=f"Time off cancelled for {plate}",
        message=f"Your agency cancelled the time off for {plate} on {range_label(row.starts_on, row.ends_on)}: {note}",
        action="partner_time_off_cancelled",
    )
    await db.commit()
    await db.refresh(row)
    return await _out(db, user.tenant_id, row, cars.get(row.vehicle_id))
