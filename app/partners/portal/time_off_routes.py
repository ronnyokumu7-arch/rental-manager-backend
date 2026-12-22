"""A partner asks for days when their car is kept free, and follows the answer.

Runs in the partner's RLS session. The database only lets a partner create a
pending request for their own car and only lets them cancel their own pending
request (partner_time_off_partner_guard); the checks here give friendly errors.
"""
from typing import Optional

from fastapi import APIRouter, Depends, Query, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import BadRequestError, ConflictError, NotFoundError
from app.db.database import get_db
from app.models.notifications import NotificationPriority, NotificationType
from app.models.tenants import Tenant
from app.models.vehicles import Vehicle
from app.partners.agency.lookups import local_today
from app.partners.dependencies import get_current_partner
from app.partners.models import Partner, PartnerTimeOff
from app.partners.portal.car_care import _own_car
from app.partners.portal.schemas import PortalTimeOffIn, PortalTimeOffOut
from app.partners.portal.wording import car_name
from app.partners.security import utcnow
from app.partners.time_off import KIND_LABEL, check_request_dates, personal_cost, personal_prices, range_label
from app.services.notification import NotificationService

router = APIRouter(prefix="/partner/time-off", tags=["partner-portal"])


def _out(row: PartnerTimeOff, plate: Optional[str], name: Optional[str], prices: Optional[dict] = None) -> PortalTimeOffOut:
    days = (row.ends_on - row.starts_on).days + 1
    return PortalTimeOffOut(
        cost=personal_cost(row.kind, days, (prices or {}).get(row.vehicle_id)),
        id=row.id,
        vehicle_id=row.vehicle_id,
        plate_number=plate,
        car_name=name,
        kind=row.kind,
        starts_on=row.starts_on,
        ends_on=row.ends_on,
        days=(row.ends_on - row.starts_on).days + 1,
        note=row.partner_note,
        status=row.status,
        agency_note=row.agency_note,
        decided_at=row.decided_at,
        created_at=row.created_at,
    )


async def _cars(db: AsyncSession, partner: Partner, ids: set[int]) -> dict[int, tuple[str, str]]:
    """Plate and name for the partner's CURRENT cars only (RLS hides former ones)."""
    if not ids:
        return {}
    rows = (
        await db.execute(
            select(Vehicle.id, Vehicle.plate_number, Vehicle.year, Vehicle.make, Vehicle.model).where(
                Vehicle.id.in_(ids), Vehicle.partner_id == partner.id, Vehicle.tenant_id == partner.tenant_id
            )
        )
    ).all()
    return {r.id: (r.plate_number, car_name(r.make, r.model, r.year)) for r in rows}


@router.get("", response_model=list[PortalTimeOffOut])
async def list_time_off(
    vehicle_id: Optional[int] = Query(None),
    partner: Partner = Depends(get_current_partner),
    db: AsyncSession = Depends(get_db),
):
    stmt = select(PartnerTimeOff).where(
        PartnerTimeOff.tenant_id == partner.tenant_id, PartnerTimeOff.partner_id == partner.id
    )
    if vehicle_id is not None:
        stmt = stmt.where(PartnerTimeOff.vehicle_id == vehicle_id)
    rows = (await db.execute(stmt.order_by(PartnerTimeOff.starts_on.desc(), PartnerTimeOff.id.desc()).limit(100))).scalars().all()
    cars = await _cars(db, partner, {r.vehicle_id for r in rows})
    prices = await personal_prices(db, partner.tenant_id, partner.id, {r.vehicle_id for r in rows})
    return [_out(r, *cars.get(r.vehicle_id, (None, None)), prices) for r in rows]


@router.post("", response_model=PortalTimeOffOut, status_code=status.HTTP_201_CREATED)
async def request_time_off(
    payload: PortalTimeOffIn,
    partner: Partner = Depends(get_current_partner),
    db: AsyncSession = Depends(get_db),
):
    vehicle, assignment = await _own_car(db, partner, payload.vehicle_id)
    if assignment.agreement_id is None:
        raise BadRequestError(
            title="Sign your contract first",
            message="You can ask for time off once your partnership contract is signed by both sides.",
        )
    check_request_dates(payload.starts_on, payload.ends_on, local_today(utcnow()))

    overlapping = (
        await db.execute(
            select(PartnerTimeOff.id).where(
                PartnerTimeOff.tenant_id == partner.tenant_id,
                PartnerTimeOff.partner_id == partner.id,
                PartnerTimeOff.vehicle_id == vehicle.id,
                PartnerTimeOff.status.in_(("pending", "approved")),
                PartnerTimeOff.starts_on <= payload.ends_on,
                PartnerTimeOff.ends_on >= payload.starts_on,
            ).limit(1)
        )
    ).first()
    if overlapping:
        raise ConflictError(
            title="Already asked",
            message="You already have time off asked for or approved on some of these days for this car.",
        )

    note = " ".join((payload.note or "").split()) or None
    row = PartnerTimeOff(
        tenant_id=partner.tenant_id,
        partner_id=partner.id,
        vehicle_id=vehicle.id,
        kind=payload.kind,
        starts_on=payload.starts_on,
        ends_on=payload.ends_on,
        partner_note=note,
        status="pending",
    )
    db.add(row)
    await db.flush()

    owner_id = (await db.execute(select(Tenant.owner_id).where(Tenant.id == partner.tenant_id))).scalar_one_or_none()
    if owner_id is not None:
        await NotificationService.create(
            db=db,
            tenant_id=partner.tenant_id,
            user_ids=owner_id,
            type=NotificationType.vehicle,
            priority=NotificationPriority.high,
            title=f"Time off asked for {vehicle.plate_number}",
            message=(
                f"{partner.full_name} asks to keep {vehicle.plate_number} free for {KIND_LABEL[payload.kind]} "
                f"on {range_label(payload.starts_on, payload.ends_on)}."
            ),
            action_url=f"/dashboard/partners/{partner.id}",
            payload={"partner_id": partner.id, "vehicle_id": vehicle.id, "action_label": "Review request"},
        )
    await db.commit()
    await db.refresh(row)
    prices = await personal_prices(db, partner.tenant_id, partner.id, {row.vehicle_id})
    return _out(row, vehicle.plate_number, car_name(vehicle.make, vehicle.model, vehicle.year), prices)


@router.post("/{time_off_id}/cancel", response_model=PortalTimeOffOut)
async def cancel_time_off(
    time_off_id: int,
    partner: Partner = Depends(get_current_partner),
    db: AsyncSession = Depends(get_db),
):
    row = (
        await db.execute(
            select(PartnerTimeOff).where(
                PartnerTimeOff.id == time_off_id,
                PartnerTimeOff.tenant_id == partner.tenant_id,
                PartnerTimeOff.partner_id == partner.id,
            ).with_for_update()
        )
    ).scalar_one_or_none()
    if row is None:
        raise NotFoundError(title="Request not found", message="We couldn't find this request.")
    if row.status != "pending":
        raise BadRequestError(
            title="Can't cancel",
            message="Only a request still waiting for your agency can be cancelled. Ask your agency to change an approved one.",
        )
    row.status = "cancelled"
    await db.commit()
    await db.refresh(row)
    cars = await _cars(db, partner, {row.vehicle_id})
    prices = await personal_prices(db, partner.tenant_id, partner.id, {row.vehicle_id})
    return _out(row, *cars.get(row.vehicle_id, (None, None)), prices)
