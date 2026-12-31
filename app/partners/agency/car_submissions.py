"""Agency admins reviewing cars their partners offer.

Approving creates the fleet car (awaiting activation, like any new car), links
it to the partner at the agreed daily rate, and copies the insurance details
and documents across. The client price is set here too; the partner never
sees it.
"""
import logging
from datetime import datetime, timezone
from decimal import Decimal
from typing import Optional

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import BadRequestError, ConflictError, NotFoundError
from app.core.limiter import limiter
from app.core.money import WholeMoney
from app.db.database import get_db
from app.dependencies.commission_lock import require_not_commission_locked
from app.models.users import User
from app.models.vehicles import Vehicle, VehicleStatus
from app.partners.agency.deps import require_partner_admin
from app.partners.agency.lookups import get_partner, live_agreement, local_today
from app.partners.agency.schemas import MAX_AMOUNT
from app.partners.car_submissions import CarSubmissionOut, clean_text, plate_key, submission_out
from app.partners.contracts import ensure_cars_can_change, signed_contract
from app.partners.documents import document_response
from app.partners.models import PartnerCarSubmission, PartnerNotification, PartnerVehicleAssignment
from app.partners.portal.schemas import DocumentKind
from app.partners.security import utcnow
from app.services.activity_logs.service import ActivityLogService
from app.services.cache import invalidate_vehicle_cache
from app.services.vehicle_tasks import VehicleTaskService
from app.partners.contract_terms import rate_text

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/partners")


class ApproveCarIn(BaseModel):
    model_config = {"extra": "forbid"}

    # The partner's rate, per day or per month as the partner chose in the offer.
    partner_daily_rate: Decimal = Field(..., gt=0, le=MAX_AMOUNT, max_digits=10, decimal_places=2)
    # Monthly cars: what a personal-use day costs the partner (empty = 5% of the monthly pay).
    personal_rate: Optional[Decimal] = Field(default=None, gt=0, le=MAX_AMOUNT, max_digits=10, decimal_places=2)
    client_daily_rate: WholeMoney = Field(..., gt=0, le=MAX_AMOUNT, max_digits=10, decimal_places=2)
    current_mileage: Optional[int] = Field(default=None, ge=0, le=2_000_000)
    note: Optional[str] = Field(default=None, max_length=500)


class NoteIn(BaseModel):
    model_config = {"extra": "forbid"}
    note: str = Field(min_length=3, max_length=500)


async def _submission(db: AsyncSession, tenant_id: int, partner_id: int, submission_id: int, *, lock: bool = False):
    stmt = select(PartnerCarSubmission).where(
        PartnerCarSubmission.id == submission_id,
        PartnerCarSubmission.tenant_id == tenant_id,
        PartnerCarSubmission.partner_id == partner_id,
        PartnerCarSubmission.status != "draft",  # drafts are the partner's own business
    )
    if lock:
        stmt = stmt.with_for_update()
    row = (await db.execute(stmt)).scalar_one_or_none()
    if row is None:
        raise NotFoundError(title="Car not found", message="This partner hasn't offered this car.")
    return row


def _require_submitted(s: PartnerCarSubmission) -> None:
    if s.status != "submitted":
        raise BadRequestError(title="Not waiting for review", message="This car isn't waiting for your review.")


async def _finish(
    db: AsyncSession, user: User, s: PartnerCarSubmission, status: str, note: Optional[str],
    title: str, message: str, action: str,
) -> None:
    s.status = status
    s.agency_note = note
    s.decided_at = utcnow() if status in ("approved", "declined") else None
    s.decided_by = user.id if status in ("approved", "declined") else None
    db.add(PartnerNotification(
        tenant_id=s.tenant_id,
        partner_id=s.partner_id,
        type="car_submission",
        title=title,
        message=message,
        action_url=f"/partner/cars/{s.vehicle_id}" if s.vehicle_id else "/partner/cars",
    ))
    await ActivityLogService.log(
        db=db,
        tenant_id=user.tenant_id,
        user_id=user.id,
        action=action,
        label=title,
        target_type="partner",
        target_id=s.partner_id,
        details={"submission_id": s.id, "plate_number": s.plate_number, "vehicle_id": s.vehicle_id},
        priority=3,
    )


@router.get("/{partner_id}/car-submissions", response_model=list[CarSubmissionOut])
async def list_car_submissions(
    partner_id: int,
    user: User = Depends(require_partner_admin),
    db: AsyncSession = Depends(get_db),
):
    await get_partner(db, user.tenant_id, partner_id)
    rows = (
        await db.execute(
            select(PartnerCarSubmission)
            .where(
                PartnerCarSubmission.tenant_id == user.tenant_id,
                PartnerCarSubmission.partner_id == partner_id,
                PartnerCarSubmission.status != "draft",
            )
            .order_by(PartnerCarSubmission.submitted_at.desc().nulls_last(), PartnerCarSubmission.id.desc())
            .limit(50)
        )
    ).scalars().all()
    today = local_today(utcnow())
    return [submission_out(r, today) for r in rows]


@router.get("/{partner_id}/car-submissions/{submission_id}/documents/{kind}")
async def open_car_submission_document(
    partner_id: int,
    submission_id: int,
    kind: DocumentKind,
    link: bool = Query(False),
    user: User = Depends(require_partner_admin),
    db: AsyncSession = Depends(get_db),
):
    s = await _submission(db, user.tenant_id, partner_id, submission_id)
    return document_response(getattr(s, f"{kind}_doc"), user.tenant_id, link)


@router.post("/{partner_id}/car-submissions/{submission_id}/approve", response_model=CarSubmissionOut)
@limiter.limit("30/minute")
async def approve_car_submission(
    request: Request,
    partner_id: int,
    submission_id: int,
    payload: ApproveCarIn,
    user: User = Depends(require_partner_admin),
    _unlocked: User = Depends(require_not_commission_locked),
    db: AsyncSession = Depends(get_db),
):
    partner = await get_partner(db, user.tenant_id, partner_id)
    await ensure_cars_can_change(db, user.tenant_id, partner_id)
    # The car waits (no agreement, earns nothing) until a signature covers it: the contract,
    # or an add-on once one is signed. Only a partnership live before contracts existed takes it at once.
    agreement = await live_agreement(db, user.tenant_id, partner_id)
    signed = await signed_contract(db, user.tenant_id, partner_id)
    link_now = agreement is not None and signed is None
    s = await _submission(db, user.tenant_id, partner_id, submission_id, lock=True)
    _require_submitted(s)
    rate_type = s.rate_type or "daily"
    if payload.personal_rate is not None and rate_type != "monthly":
        raise BadRequestError(
            title="Not a monthly rate",
            message="The partner chose a daily rate for this car, so there's no personal-use price.",
            field_errors={"personal_rate": "Daily-rate car"},
        )
    if s.insurance_expiry is None or s.insurance_expiry <= local_today(utcnow()):
        raise BadRequestError(
            title="Insurance has expired",
            message="This car's insurance has expired since it was sent. Ask the partner for changes.",
        )

    key = plate_key(s.plate_number)
    taken = (
        await db.execute(
            select(Vehicle.plate_number).where(
                Vehicle.tenant_id == user.tenant_id,
                func.upper(func.replace(Vehicle.plate_number, " ", "")) == key,
            ).limit(1)
        )
    ).scalar_one_or_none()
    if taken:
        raise ConflictError(
            title="Plate already in your fleet",
            message=f"{taken} is already in your fleet (it may be archived). Check it, or decline this one.",
        )

    expiry = s.insurance_expiry
    mileage = payload.current_mileage if payload.current_mileage is not None else (s.current_mileage or 0)
    # A corrected mileage can overtake the owner's next-service figure; drop it rather than store nonsense.
    next_service = s.next_service_km if s.next_service_km and s.next_service_km > mileage else None
    vehicle = Vehicle(
        tenant_id=user.tenant_id,
        partner_id=partner.id,
        make=s.make,
        model=s.model,
        year=s.year,
        plate_number=s.plate_number,
        status=VehicleStatus.pending_activation,
        daily_rate=payload.client_daily_rate,
        current_mileage=mileage,
        insurance_number=s.insurance_number,
        insurance_expiry=datetime(expiry.year, expiry.month, expiry.day, 12, tzinfo=timezone.utc),
        insurance_doc=s.insurance_doc,
        inspection_doc=s.inspection_doc,
        service_doc=s.service_doc,
        next_service_km=next_service,
        body_type=s.body_type,
        seats=s.seats,
        features=list(s.features or []),
    )
    db.add(vehicle)
    try:
        await db.flush()
    except IntegrityError:
        await db.rollback()
        raise ConflictError(title="Plate already in your fleet", message=f"{s.plate_number} was just added to your fleet.")

    db.add(PartnerVehicleAssignment(
        tenant_id=user.tenant_id,
        partner_id=partner.id,
        vehicle_id=vehicle.id,
        agreement_id=agreement.id if link_now else None,
        daily_rate=payload.partner_daily_rate,
        rate_type=rate_type,
        personal_rate=payload.personal_rate,
        earns_from=local_today(utcnow()) if link_now else None,
        assigned_at=utcnow(),
        created_by=user.id,
    ))
    s.vehicle_id = vehicle.id
    note = clean_text(payload.note)
    await _finish(
        db, user, s, "approved", note,
        title=f"{s.plate_number} accepted",
        message=(
            f"Your agency accepted your {s.make} {s.model} ({s.plate_number}) at "
            f"{rate_text(payload.partner_daily_rate, rate_type)}. "
            + ("It starts earning once it's ready for clients." if link_now else
               "It starts earning once you both sign an add-on for it." if signed else
               "It starts earning once your contract is signed.")
            + (f" {note}" if note else "")
        ),
        action="partner_car_approved",
    )
    await db.commit()
    await db.refresh(s)

    # Same follow-up as any new fleet car (inspection and activation tasks).
    try:
        await VehicleTaskService.on_vehicle_created(db, vehicle, vehicle.tenant_id)
        await VehicleTaskService.dispatch_lifecycle_tasks(db, vehicle, "created")
    except Exception:
        logger.exception("Lifecycle tasks failed for partner car %s", vehicle.id)
    await invalidate_vehicle_cache(user.tenant_id)
    return submission_out(s, local_today(utcnow()))


@router.post("/{partner_id}/car-submissions/{submission_id}/request-changes", response_model=CarSubmissionOut)
async def request_car_changes(
    partner_id: int,
    submission_id: int,
    payload: NoteIn,
    user: User = Depends(require_partner_admin),
    db: AsyncSession = Depends(get_db),
):
    await get_partner(db, user.tenant_id, partner_id)
    s = await _submission(db, user.tenant_id, partner_id, submission_id, lock=True)
    _require_submitted(s)
    note = clean_text(payload.note)
    await _finish(
        db, user, s, "changes_requested", note,
        title=f"Changes needed on {s.plate_number}",
        message=f"Your agency asks for changes before accepting {s.plate_number}: {note}",
        action="partner_car_changes_requested",
    )
    await db.commit()
    await db.refresh(s)
    return submission_out(s, local_today(utcnow()))


@router.post("/{partner_id}/car-submissions/{submission_id}/decline", response_model=CarSubmissionOut)
async def decline_car_submission(
    partner_id: int,
    submission_id: int,
    payload: NoteIn,
    user: User = Depends(require_partner_admin),
    db: AsyncSession = Depends(get_db),
):
    await get_partner(db, user.tenant_id, partner_id)
    s = await _submission(db, user.tenant_id, partner_id, submission_id, lock=True)
    _require_submitted(s)
    note = clean_text(payload.note)
    await _finish(
        db, user, s, "declined", note,
        title=f"{s.plate_number} not accepted",
        message=f"Your agency didn't accept {s.plate_number}: {note}",
        action="partner_car_declined",
    )
    await db.commit()
    await db.refresh(s)
    return submission_out(s, local_today(utcnow()))
