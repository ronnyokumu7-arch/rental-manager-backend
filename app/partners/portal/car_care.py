"""A partner looking after their own car: insurance, documents, features.

Changes go live at once and the agency is notified. Identity (make, model,
year, plate, VIN), pricing, mileage and status stay with the agency.

Defence in depth:
- every route runs in the partner's RLS session, so other partners' cars and
  every core table are invisible to it;
- the car must be the partner's AND currently assigned to them;
- the request schema forbids unknown fields;
- a database trigger (vehicles_partner_update_guard) refuses any change by a
  partner session outside the insurance, document and feature columns.
"""
import re
from datetime import datetime, timezone
from typing import Optional

from fastapi import APIRouter, Depends, File, Query, UploadFile
from fastapi.responses import JSONResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import BadRequestError, NotFoundError
from app.db.database import get_db
from app.models.notifications import NotificationPriority, NotificationType
from app.models.tenants import Tenant
from app.models.vehicles import Vehicle
from app.partners.dependencies import get_current_partner
from app.partners.models import Partner, PartnerTrip, PartnerTripStatus, PartnerVehicleAssignment
from app.partners.portal.schemas import DocumentKind, PortalCarDetailOut, PortalCarUpdateIn
from app.partners.portal.wording import car_state, clean_features, insurance_status, service_status
from app.partners.security import utcnow
from app.routers.files import SIGNED_URL_TTL_SECONDS, stored_file_response
from app.services.cache import invalidate_vehicle_cache
from app.services.notification import NotificationService
from app.services.storage import get_backend, upload_file

router = APIRouter(prefix="/partner/cars", tags=["partner-portal"])

MAX_DOCUMENT_BYTES = 10 * 1024 * 1024
DOCUMENT_TYPES = {"application/pdf", "image/jpeg", "image/png", "image/webp", "image/heic", "image/heif"}
DOCUMENT_LABEL = {"insurance": "insurance document", "inspection": "inspection report"}
_STORED = re.compile(r"/api/v1/files/tenant_(\d+)/(compliance)/([A-Za-z0-9_.-]+)$")


async def _own_car(db: AsyncSession, partner: Partner, vehicle_id: int) -> tuple[Vehicle, PartnerVehicleAssignment]:
    """The partner's car, only while it is assigned to them. 404 otherwise (no enumeration)."""
    row = (
        await db.execute(
            select(Vehicle, PartnerVehicleAssignment)
            .join(PartnerVehicleAssignment, PartnerVehicleAssignment.vehicle_id == Vehicle.id)
            .where(
                Vehicle.id == vehicle_id,
                Vehicle.tenant_id == partner.tenant_id,
                Vehicle.partner_id == partner.id,
                PartnerVehicleAssignment.tenant_id == partner.tenant_id,
                PartnerVehicleAssignment.partner_id == partner.id,
                PartnerVehicleAssignment.unassigned_at.is_(None),
            )
        )
    ).first()
    if row is None:
        raise NotFoundError(title="Car not found", message="We couldn't find this car on your account.")
    return row[0], row[1]


async def _detail(db: AsyncSession, partner: Partner, vehicle: Vehicle, assignment: PartnerVehicleAssignment) -> PortalCarDetailOut:
    running = (
        await db.execute(
            select(PartnerTrip.id).where(
                PartnerTrip.tenant_id == partner.tenant_id,
                PartnerTrip.partner_id == partner.id,
                PartnerTrip.vehicle_id == vehicle.id,
                PartnerTrip.status == PartnerTripStatus.active,
            ).limit(1)
        )
    ).first()
    status = vehicle.status.value if hasattr(vehicle.status, "value") else str(vehicle.status)
    return PortalCarDetailOut(
        vehicle_id=vehicle.id,
        make=vehicle.make,
        model=vehicle.model,
        year=vehicle.year,
        plate_number=vehicle.plate_number,
        state=car_state(status, running is not None),
        daily_rate=assignment.daily_rate,
        with_partner_since=assignment.assigned_at,
        current_mileage=vehicle.current_mileage or 0,
        next_service_km=vehicle.next_service_km,
        service_status=service_status(vehicle.current_mileage, vehicle.next_service_km),
        insurance_number=vehicle.insurance_number,
        insurance_expiry=vehicle.insurance_expiry,
        insurance_status=insurance_status(vehicle.insurance_expiry, utcnow().date()),
        has_insurance_doc=bool(vehicle.insurance_doc),
        has_inspection_doc=bool(vehicle.inspection_doc),
        features=list(vehicle.features or []),
    )


async def _tell_agency(db: AsyncSession, partner: Partner, vehicle: Vehicle, what: str) -> None:
    """Notify the agency owner. The partner session may read its own agency row only."""
    owner_id = (await db.execute(select(Tenant.owner_id).where(Tenant.id == partner.tenant_id))).scalar_one_or_none()
    if owner_id is None:
        return
    await NotificationService.create(
        db=db,
        tenant_id=partner.tenant_id,
        user_ids=owner_id,
        type=NotificationType.vehicle,
        priority=NotificationPriority.normal,
        title=f"{partner.full_name} updated {vehicle.plate_number}",
        message=f"{partner.full_name} {what} for {vehicle.make} {vehicle.model} ({vehicle.plate_number}).",
        action_url=f"/dashboard/fleet/{vehicle.id}",
        payload={"vehicle_id": vehicle.id, "partner_id": partner.id, "action_label": "View car"},
    )


@router.get("/{vehicle_id}", response_model=PortalCarDetailOut)
async def car_detail(
    vehicle_id: int,
    partner: Partner = Depends(get_current_partner),
    db: AsyncSession = Depends(get_db),
):
    vehicle, assignment = await _own_car(db, partner, vehicle_id)
    return await _detail(db, partner, vehicle, assignment)


@router.patch("/{vehicle_id}", response_model=PortalCarDetailOut)
async def update_car(
    vehicle_id: int,
    payload: PortalCarUpdateIn,
    partner: Partner = Depends(get_current_partner),
    db: AsyncSession = Depends(get_db),
):
    vehicle, assignment = await _own_car(db, partner, vehicle_id)
    changes = payload.model_dump(exclude_unset=True)
    changed: list[str] = []

    if "insurance_number" in changes:
        number = " ".join((changes["insurance_number"] or "").split()) or None
        if number != vehicle.insurance_number:
            vehicle.insurance_number = number
            changed.append("insurance number")
    if "insurance_expiry" in changes:
        expiry = changes["insurance_expiry"]
        if expiry is not None and expiry <= utcnow().date():
            raise BadRequestError(
                title="Check the expiry date",
                message="The insurance expiry date must be in the future.",
                field_errors={"insurance_expiry": "Choose a future date"},
            )
        current = vehicle.insurance_expiry.date() if vehicle.insurance_expiry else None
        if expiry != current:
            vehicle.insurance_expiry = (
                datetime(expiry.year, expiry.month, expiry.day, 12, tzinfo=timezone.utc) if expiry else None
            )
            changed.append("insurance expiry date")
    if "features" in changes:
        features = clean_features(changes["features"])
        if features != list(vehicle.features or []):
            vehicle.features = features
            changed.append("features")

    if changed:
        await _tell_agency(db, partner, vehicle, "updated the " + " and ".join(changed))
        await db.commit()
        await db.refresh(vehicle)
        await invalidate_vehicle_cache(partner.tenant_id)
    return await _detail(db, partner, vehicle, assignment)


@router.post("/{vehicle_id}/documents/{kind}", response_model=PortalCarDetailOut)
async def upload_document(
    vehicle_id: int,
    kind: DocumentKind,
    file: UploadFile = File(...),
    partner: Partner = Depends(get_current_partner),
    db: AsyncSession = Depends(get_db),
):
    vehicle, assignment = await _own_car(db, partner, vehicle_id)
    if file.content_type not in DOCUMENT_TYPES:
        raise BadRequestError(title="File type not supported", message="Upload a PDF or a photo (JPG, PNG, WebP or HEIC).")
    if file.size is not None and file.size > MAX_DOCUMENT_BYTES:
        raise BadRequestError(title="File too large", message="The file is over 10 MB. Please upload a smaller copy.")

    url = await upload_file(file, partner.tenant_id, "compliance")
    setattr(vehicle, f"{kind}_doc", url)
    await _tell_agency(db, partner, vehicle, f"uploaded a new {DOCUMENT_LABEL[kind]}")
    await db.commit()
    await db.refresh(vehicle)
    await invalidate_vehicle_cache(partner.tenant_id)
    return await _detail(db, partner, vehicle, assignment)


@router.get("/{vehicle_id}/documents/{kind}")
async def open_document(
    vehicle_id: int,
    kind: DocumentKind,
    link: bool = Query(False, description="Return a short-lived signed link instead of the file"),
    partner: Partner = Depends(get_current_partner),
    db: AsyncSession = Depends(get_db),
):
    vehicle, _ = await _own_car(db, partner, vehicle_id)
    stored: Optional[str] = getattr(vehicle, f"{kind}_doc")
    match = _STORED.search(stored or "")
    # Only this agency's compliance files, and only the one stored on this car.
    if match is None or int(match.group(1)) != partner.tenant_id:
        raise NotFoundError(title="No document yet", message="There is no document here yet.")
    tenant_id, category, filename = int(match.group(1)), match.group(2), match.group(3)

    if link:
        signed = get_backend().signed_url(f"tenant_{tenant_id}/{category}/{filename}", ttl_seconds=SIGNED_URL_TTL_SECONDS)
        return JSONResponse(
            content={"url": signed},
            headers={"Cache-Control": "no-store, private", "Pragma": "no-cache"},
        )
    return stored_file_response(tenant_id, category, filename)
