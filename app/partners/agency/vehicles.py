"""Partner cars: assign, change the daily partner rate, remove.

A trip freezes the partner rate when it starts, so rate changes and removals
never alter a trip that is already running.
"""
from fastapi import APIRouter, Depends, Request, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import BadRequestError, ConflictError, NotFoundError
from app.core.limiter import limiter
from app.db.database import get_db
from app.models.users import User
from app.models.vehicles import Vehicle, VehicleStatus
from app.partners.agency.deps import require_partner_admin
from app.partners.agency.lookups import get_partner, live_agreement
from app.partners.agency.presenters import vehicle_out
from app.partners.agency.schemas import VehicleAssignIn, VehicleRateIn
from app.partners.addendums import record_take_back, replace_rate
from app.partners.contracts import ensure_cars_can_change, reference as contract_reference, signed_contract, signer_name
from app.partners.models import Partner, PartnerNotification, PartnerTrip, PartnerTripStatus, PartnerVehicleAssignment
from app.partners.security import utcnow
from app.schemas.standard_response import success_with_data
from app.services.activity_logs.service import ActivityLogService
from app.partners.agency.lookups import local_today
from app.partners.contract_terms import rate_text

router = APIRouter(prefix="/partners")


async def _log(db: AsyncSession, user: User, action: str, label: str, partner_id: int, vehicle: Vehicle, **details) -> None:
    await ActivityLogService.log(
        db=db,
        tenant_id=user.tenant_id,
        user_id=user.id,
        action=action,
        label=label,
        target_type="partner",
        target_id=partner_id,
        details={"vehicle_id": vehicle.id, "plate_number": vehicle.plate_number, **details},
    )


async def _agency_vehicle(db: AsyncSession, tenant_id: int, vehicle_id: int) -> Vehicle:
    vehicle = (
        await db.execute(
            select(Vehicle).where(Vehicle.id == vehicle_id, Vehicle.tenant_id == tenant_id).with_for_update()
        )
    ).scalar_one_or_none()
    if vehicle is None:
        raise NotFoundError(title="Vehicle Not Found", message="This vehicle isn't in your fleet.")
    return vehicle


async def _open_assignment(
    db: AsyncSession, tenant_id: int, partner_id: int, vehicle_id: int
) -> PartnerVehicleAssignment:
    assignment = (
        await db.execute(
            select(PartnerVehicleAssignment)
            .where(
                PartnerVehicleAssignment.tenant_id == tenant_id,
                PartnerVehicleAssignment.partner_id == partner_id,
                PartnerVehicleAssignment.vehicle_id == vehicle_id,
                PartnerVehicleAssignment.unassigned_at.is_(None),
            )
            .with_for_update()
        )
    ).scalar_one_or_none()
    if assignment is None:
        raise NotFoundError(title="Not This Partner's Car", message="This car isn't assigned to this partner.")
    return assignment


@router.get("/vehicles/assignable")
async def assignable_vehicles(
    user: User = Depends(require_partner_admin),
    db: AsyncSession = Depends(get_db),
):
    """Fleet cars that aren't anyone's partner car (and aren't retired/archived)."""
    rows = (
        await db.execute(
            select(Vehicle)
            .where(
                Vehicle.tenant_id == user.tenant_id,
                Vehicle.partner_id.is_(None),
                Vehicle.is_archived.is_(False),
                Vehicle.status != VehicleStatus.retired,
            )
            .order_by(Vehicle.make, Vehicle.model, Vehicle.plate_number)
        )
    ).scalars().all()
    return [
        {"id": v.id, "make": v.make, "model": v.model, "year": v.year, "plate_number": v.plate_number}
        for v in rows
    ]


@router.post("/{partner_id}/vehicles", status_code=status.HTTP_201_CREATED)
@limiter.limit("30/minute")
async def assign_vehicle(
    request: Request,
    partner_id: int,
    payload: VehicleAssignIn,
    user: User = Depends(require_partner_admin),
    db: AsyncSession = Depends(get_db),
):
    partner = await get_partner(db, user.tenant_id, partner_id)
    if not partner.is_active or partner.is_suspended:
        raise BadRequestError(title="Partner Unavailable", message=f"{partner.full_name}'s account is suspended or inactive.")
    await ensure_cars_can_change(db, user.tenant_id, partner_id)
    agreement = await live_agreement(db, user.tenant_id, partner_id)
    signed = await signed_contract(db, user.tenant_id, partner_id)
    # The car waits (no agreement, earns nothing) until a signature covers it: the contract,
    # or an add-on once a contract is signed. Only a partnership that went live before
    # contracts existed (live, no signed contract) takes cars at once.
    link_now = agreement is not None and signed is None
    vehicle = await _agency_vehicle(db, user.tenant_id, payload.vehicle_id)
    if vehicle.is_archived or vehicle.status == VehicleStatus.retired:
        raise BadRequestError(title="Vehicle Unavailable", message="Archived or retired cars can't be assigned.")
    if vehicle.partner_id is not None:
        raise ConflictError(
            title="Already A Partner Car",
            message="This car already belongs to a partner. Remove it from them first.",
        )

    assignment = PartnerVehicleAssignment(
        tenant_id=user.tenant_id,
        partner_id=partner.id,
        vehicle_id=vehicle.id,
        agreement_id=agreement.id if link_now else None,
        daily_rate=payload.daily_rate,
        rate_type=payload.rate_type,
        personal_rate=payload.personal_rate,
        earns_from=local_today(utcnow()) if link_now else None,
        assigned_at=utcnow(),
        created_by=user.id,
    )
    db.add(assignment)
    vehicle.partner_id = partner.id
    try:
        await db.flush()
    except IntegrityError:  # another admin assigned it at the same moment
        await db.rollback()
        raise ConflictError(title="Already A Partner Car", message="This car was just assigned to a partner.")
    await _log(db, user, "partner_vehicle_assigned", "Partner Car Assigned", partner.id, vehicle,
               daily_rate=str(payload.daily_rate), rate_type=payload.rate_type)
    await db.commit()
    monthly = payload.rate_type == "monthly"
    return success_with_data(
        "Car Assigned",
        f"{vehicle.plate_number} now belongs to {partner.full_name} at {rate_text(payload.daily_rate, payload.rate_type)}. "
        + (("It earns from today." if monthly else "It earns from the next trip that starts.") if link_now else
           "It earns once the partner signs an add-on for it. Send the add-on from the contract card." if signed else
           "It will be listed in their contract and earns from its first trip after the contract is signed."),
        {"vehicle": vehicle_out(assignment, vehicle).model_dump(mode="json")},
    )


@router.patch("/{partner_id}/vehicles/{vehicle_id}")
@limiter.limit("30/minute")
async def change_vehicle_rate(
    request: Request,
    partner_id: int,
    vehicle_id: int,
    payload: VehicleRateIn,
    user: User = Depends(require_partner_admin),
    db: AsyncSession = Depends(get_db),
):
    partner = await get_partner(db, user.tenant_id, partner_id)
    await ensure_cars_can_change(db, user.tenant_id, partner_id)
    vehicle = await _agency_vehicle(db, user.tenant_id, vehicle_id)
    current = await _open_assignment(db, user.tenant_id, partner_id, vehicle_id)
    rate_type = payload.rate_type or current.rate_type or "daily"
    if payload.personal_rate is not None and rate_type != "monthly":
        raise BadRequestError(title="Not a monthly rate", message="A personal-use price only applies to cars on a monthly rate.")
    new = (payload.daily_rate, rate_type, payload.personal_rate if rate_type == "monthly" else None)
    now_terms = (current.daily_rate, current.rate_type or "daily", current.personal_rate)
    proposed = (
        (current.proposed_daily_rate, current.proposed_rate_type, current.proposed_personal_rate)
        if current.proposed_daily_rate is not None else None
    )

    if current.agreement_id is not None and await signed_contract(db, user.tenant_id, partner_id) is not None:
        # Under a signed contract a new rate waits for the partner's signature on an add-on.
        if new == now_terms:
            if proposed is None:
                raise BadRequestError(title="Same Rate", message="That's already this car's partner rate.")
            current.proposed_daily_rate = current.proposed_rate_type = current.proposed_personal_rate = None
            message = (f"The proposed new rate for {vehicle.plate_number} is withdrawn. "
                       f"It keeps earning {rate_text(current.daily_rate, current.rate_type)}.")
        elif new == proposed:
            raise BadRequestError(title="Same Rate", message="That new rate is already waiting for the partner's signature.")
        else:
            current.proposed_daily_rate, current.proposed_rate_type, current.proposed_personal_rate = new
            message = (
                f"{rate_text(new[0], new[1])} for {vehicle.plate_number} waits for the partner to sign an add-on. "
                f"Until then it earns {rate_text(current.daily_rate, current.rate_type)}. Send the add-on from the contract card."
            )
        await db.flush()
        await _log(
            db, user, "partner_vehicle_rate_proposed", "Partner Car Rate Proposed", partner.id, vehicle,
            current_rate=str(current.daily_rate), proposed_rate=str(current.proposed_daily_rate),
            proposed_rate_type=current.proposed_rate_type,
        )
        await db.commit()
        return success_with_data("Rate Waiting For Signature", message, {"vehicle": vehicle_out(current, vehicle).model_dump(mode="json")})

    if new == now_terms:
        raise BadRequestError(title="Same Rate", message="That's already this car's partner rate.")
    replacement = await replace_rate(db, current, new[0], user.id, current.agreement_id, new[1], new[2])
    await _log(
        db, user, "partner_vehicle_rate_changed", "Partner Car Rate Changed", partner.id, vehicle,
        old_rate=str(current.daily_rate), new_rate=str(payload.daily_rate), rate_type=rate_type,
    )
    await db.commit()
    when = "from today" if rate_type == "monthly" else "from the next trip. A trip that's already running keeps its rate"
    return success_with_data(
        "Rate Updated",
        f"{vehicle.plate_number} now earns {rate_text(new[0], rate_type)} {when}.",
        {"vehicle": vehicle_out(replacement, vehicle).model_dump(mode="json")},
    )


@router.delete("/{partner_id}/vehicles/{vehicle_id}")
@limiter.limit("30/minute")
async def remove_vehicle(
    request: Request,
    partner_id: int,
    vehicle_id: int,
    user: User = Depends(require_partner_admin),
    db: AsyncSession = Depends(get_db),
):
    partner = await get_partner(db, user.tenant_id, partner_id)
    await ensure_cars_can_change(db, user.tenant_id, partner_id)
    vehicle = await _agency_vehicle(db, user.tenant_id, vehicle_id)
    assignment = await _open_assignment(db, user.tenant_id, partner_id, vehicle_id)

    running = (
        await db.execute(
            select(PartnerTrip.id).where(
                PartnerTrip.tenant_id == user.tenant_id,
                PartnerTrip.vehicle_id == vehicle_id,
                PartnerTrip.status == PartnerTripStatus.active,
            )
        )
    ).first()
    if running is not None:
        raise BadRequestError(
            title="Trip In Progress",
            message="This car is on a trip that's earning for the partner. Remove it after the trip ends.",
        )

    assignment.unassigned_at = utcnow()
    assignment.unassigned_by = user.id
    vehicle.partner_id = None
    # A car that was part of a signed contract leaves a notice in the partner's contract history.
    signed = await signed_contract(db, user.tenant_id, partner_id) if assignment.agreement_id else None
    agreement = await live_agreement(db, user.tenant_id, partner_id) if signed else None
    if signed and agreement:
        notice = await record_take_back(
            db, user_id=user.id, signer=signer_name(user.full_name), partner=partner, parent=signed,
            agreement=agreement, vehicle=vehicle, rate=assignment.daily_rate,
        )
        db.add(PartnerNotification(
            tenant_id=partner.tenant_id, partner_id=partner.id, type="contract",
            title=f"{vehicle.plate_number} was taken back",
            message=f"Your agency took back {vehicle.plate_number}. The notice is in your contract history.",
            action_url=f"/partner/contract/{notice.id}",
        ))
    await _log(db, user, "partner_vehicle_removed", "Partner Car Removed", partner.id, vehicle,
               **({"notice": contract_reference(notice)} if signed and agreement else {}))
    await db.commit()
    return success_with_data(
        "Car Removed",
        f"{vehicle.plate_number} no longer belongs to {partner.full_name}. Its earnings history is kept.",
        {"vehicle_id": vehicle.id},
    )


@router.get("/vehicles/{vehicle_id}/owner")
async def vehicle_owner(
    vehicle_id: int,
    user: User = Depends(require_partner_admin),
    db: AsyncSession = Depends(get_db),
):
    """Who owns this car, for the car's page: the partner it's assigned to now, or null."""
    row = (
        await db.execute(
            select(PartnerVehicleAssignment, Partner)
            .join(Partner, Partner.id == PartnerVehicleAssignment.partner_id)
            .where(
                PartnerVehicleAssignment.tenant_id == user.tenant_id,
                PartnerVehicleAssignment.vehicle_id == vehicle_id,
                PartnerVehicleAssignment.unassigned_at.is_(None),
            )
        )
    ).first()
    if row is None:
        return {"owner": None}
    assignment, partner = row
    return {
        "owner": {
            "partner_id": partner.id,
            "full_name": partner.full_name,
            "phone_number": partner.phone_number,
            "rate": float(assignment.daily_rate),
            "rate_type": assignment.rate_type,
            "earns_from": assignment.earns_from.isoformat() if assignment.earns_from else None,
            "assigned_at": assignment.assigned_at.isoformat() if assignment.assigned_at else None,
        }
    }
