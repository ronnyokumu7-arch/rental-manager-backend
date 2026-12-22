"""A partner offers a new car to their agency and follows its review.

Runs in the partner's RLS session. The database only lets a partner create a
draft, edit it while it's a draft or sent back for changes, send it, or
withdraw it before a decision (partner_car_submissions_partner_guard). The
checks here give friendly errors first.
"""
from datetime import date

from fastapi import APIRouter, Depends, File, Query, UploadFile, status
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import BadRequestError, ConflictError, NotFoundError
from app.db.database import get_db
from app.models.notifications import NotificationPriority, NotificationType
from app.models.tenants import Tenant
from app.models.vehicles import Vehicle
from app.partners.agency.lookups import local_today
from app.partners.car_submissions import (
    EDITABLE,
    MAX_OPEN_PER_PARTNER,
    OPEN,
    CarSubmissionCreateIn,
    CarSubmissionOut,
    CarSubmissionUpdateIn,
    clean_plate,
    clean_text,
    missing_items,
    plate_key,
    submission_out,
)
from app.partners.dependencies import get_current_partner
from app.partners.documents import check_next_service, document_response, store_document
from app.partners.models import Partner, PartnerCarSubmission
from app.partners.portal.schemas import DocumentKind
from app.partners.portal.wording import clean_features
from app.partners.security import utcnow
from app.services.notification import NotificationService

router = APIRouter(prefix="/partner/car-submissions", tags=["partner-portal"])


def _today() -> date:
    return local_today(utcnow())


async def _own(db: AsyncSession, partner: Partner, submission_id: int, *, lock: bool = False) -> PartnerCarSubmission:
    stmt = select(PartnerCarSubmission).where(
        PartnerCarSubmission.id == submission_id,
        PartnerCarSubmission.tenant_id == partner.tenant_id,
        PartnerCarSubmission.partner_id == partner.id,
    )
    if lock:
        stmt = stmt.with_for_update()
    row = (await db.execute(stmt)).scalar_one_or_none()
    if row is None:
        raise NotFoundError(title="Car not found", message="We couldn't find this car.")
    return row


def _require_editable(s: PartnerCarSubmission) -> None:
    if s.status not in EDITABLE:
        raise BadRequestError(
            title="Can't change it now",
            message="This car is with your agency for review. Withdraw it first if something needs fixing.",
        )


def _apply(s: PartnerCarSubmission, data: dict, today: date) -> None:
    for key, label in (("make", "Make"), ("model", "Model")):
        if key in data:
            value = clean_text(data[key])
            if not value:
                raise BadRequestError(title="Check the details", message=f"{label} is required.", field_errors={key: "Required"})
            setattr(s, key, value)
    if "year" in data and data["year"] is not None:
        if data["year"] > today.year + 1:
            raise BadRequestError(title="Check the year", message="That year is in the future.", field_errors={"year": "Check the year"})
        s.year = data["year"]
    if "plate_number" in data and data["plate_number"] is not None:
        plate = clean_plate(data["plate_number"])
        if len(plate_key(plate)) < 2:
            raise BadRequestError(title="Check the plate", message="Enter the number plate.", field_errors={"plate_number": "Required"})
        s.plate_number = plate
    if "current_mileage" in data:
        s.current_mileage = data["current_mileage"]
    if "insurance_number" in data:
        s.insurance_number = clean_text(data["insurance_number"])
    if "insurance_expiry" in data:
        expiry = data["insurance_expiry"]
        if expiry is not None and expiry <= today:
            raise BadRequestError(
                title="Check the expiry date",
                message="The insurance expiry date must be in the future.",
                field_errors={"insurance_expiry": "Choose a future date"},
            )
        s.insurance_expiry = expiry
    if "next_service_km" in data:
        s.next_service_km = data["next_service_km"]
    if "body_type" in data:
        s.body_type = data["body_type"]
    if "seats" in data:
        s.seats = data["seats"]
    if "rate_type" in data:
        s.rate_type = data["rate_type"]
    if "features" in data:
        s.features = clean_features(data["features"])
    if "note" in data:
        s.partner_note = clean_text(data["note"])
    if "next_service_km" in data or "current_mileage" in data:
        check_next_service(s.next_service_km, s.current_mileage)


async def _assert_plate_free(db: AsyncSession, partner: Partner, s: PartnerCarSubmission) -> None:
    """Not one of the partner's cars already, nor another of their open offers.

    The agency's other cars are invisible to a partner; approval checks those.
    """
    key = plate_key(s.plate_number)
    norm = lambda col: func.upper(func.replace(col, " ", ""))  # noqa: E731
    car = (
        await db.execute(
            select(Vehicle.id).where(
                Vehicle.tenant_id == partner.tenant_id, Vehicle.partner_id == partner.id, norm(Vehicle.plate_number) == key
            ).limit(1)
        )
    ).first()
    other = (
        await db.execute(
            select(PartnerCarSubmission.id).where(
                PartnerCarSubmission.tenant_id == partner.tenant_id,
                PartnerCarSubmission.partner_id == partner.id,
                PartnerCarSubmission.id != s.id,
                PartnerCarSubmission.status.in_(OPEN),
                norm(PartnerCarSubmission.plate_number) == key,
            ).limit(1)
        )
    ).first()
    if car or other:
        raise ConflictError(
            title="Car already added",
            message=f"{s.plate_number} is already on your account.",
        )


@router.get("", response_model=list[CarSubmissionOut])
async def list_submissions(partner: Partner = Depends(get_current_partner), db: AsyncSession = Depends(get_db)):
    rows = (
        await db.execute(
            select(PartnerCarSubmission)
            .where(PartnerCarSubmission.tenant_id == partner.tenant_id, PartnerCarSubmission.partner_id == partner.id)
            .order_by(PartnerCarSubmission.created_at.desc(), PartnerCarSubmission.id.desc())
            .limit(50)
        )
    ).scalars().all()
    today = _today()
    return [submission_out(r, today) for r in rows]


@router.get("/{submission_id}", response_model=CarSubmissionOut)
async def get_submission(
    submission_id: int, partner: Partner = Depends(get_current_partner), db: AsyncSession = Depends(get_db)
):
    return submission_out(await _own(db, partner, submission_id), _today())


@router.post("", response_model=CarSubmissionOut, status_code=status.HTTP_201_CREATED)
async def start_submission(
    payload: CarSubmissionCreateIn, partner: Partner = Depends(get_current_partner), db: AsyncSession = Depends(get_db)
):
    open_count = (
        await db.execute(
            select(func.count(PartnerCarSubmission.id)).where(
                PartnerCarSubmission.tenant_id == partner.tenant_id,
                PartnerCarSubmission.partner_id == partner.id,
                PartnerCarSubmission.status.in_(OPEN),
            )
        )
    ).scalar_one()
    if open_count >= MAX_OPEN_PER_PARTNER:
        raise BadRequestError(
            title="Too many cars waiting",
            message=f"You have {open_count} cars not yet decided. Finish or withdraw one before adding another.",
        )
    s = PartnerCarSubmission(tenant_id=partner.tenant_id, partner_id=partner.id, status="draft", features=[])
    _apply(s, payload.model_dump(exclude_unset=True), _today())
    await _assert_plate_free(db, partner, s)
    db.add(s)
    await db.commit()
    await db.refresh(s)
    return submission_out(s, _today())


@router.patch("/{submission_id}", response_model=CarSubmissionOut)
async def edit_submission(
    submission_id: int,
    payload: CarSubmissionUpdateIn,
    partner: Partner = Depends(get_current_partner),
    db: AsyncSession = Depends(get_db),
):
    s = await _own(db, partner, submission_id, lock=True)
    _require_editable(s)
    _apply(s, payload.model_dump(exclude_unset=True), _today())
    if "plate_number" in payload.model_fields_set:
        await _assert_plate_free(db, partner, s)
    await db.commit()
    await db.refresh(s)
    return submission_out(s, _today())


@router.post("/{submission_id}/documents/{kind}", response_model=CarSubmissionOut)
async def upload_submission_document(
    submission_id: int,
    kind: DocumentKind,
    file: UploadFile = File(...),
    partner: Partner = Depends(get_current_partner),
    db: AsyncSession = Depends(get_db),
):
    s = await _own(db, partner, submission_id, lock=True)
    _require_editable(s)
    setattr(s, f"{kind}_doc", await store_document(file, partner.tenant_id))
    await db.commit()
    await db.refresh(s)
    return submission_out(s, _today())


@router.get("/{submission_id}/documents/{kind}")
async def open_submission_document(
    submission_id: int,
    kind: DocumentKind,
    link: bool = Query(False, description="Return a short-lived signed link instead of the file"),
    partner: Partner = Depends(get_current_partner),
    db: AsyncSession = Depends(get_db),
):
    s = await _own(db, partner, submission_id)
    return document_response(getattr(s, f"{kind}_doc"), partner.tenant_id, link)


@router.post("/{submission_id}/submit", response_model=CarSubmissionOut)
async def send_for_review(
    submission_id: int, partner: Partner = Depends(get_current_partner), db: AsyncSession = Depends(get_db)
):
    s = await _own(db, partner, submission_id, lock=True)
    _require_editable(s)
    missing = missing_items(s, _today())
    if missing:
        raise BadRequestError(title="A few things are missing", message="Still needed: " + ", ".join(missing) + ".")
    await _assert_plate_free(db, partner, s)
    again = s.status == "changes_requested"
    s.status = "submitted"
    s.submitted_at = utcnow()

    owner_id = (await db.execute(select(Tenant.owner_id).where(Tenant.id == partner.tenant_id))).scalar_one_or_none()
    if owner_id is not None:
        await NotificationService.create(
            db=db,
            tenant_id=partner.tenant_id,
            user_ids=owner_id,
            type=NotificationType.vehicle,
            priority=NotificationPriority.high,
            title=f"{'Updated car' if again else 'New car'} to review: {s.plate_number}",
            message=f"{partner.full_name} {'updated' if again else 'offered'} their {s.year} {s.make} {s.model} ({s.plate_number}).",
            action_url=f"/dashboard/partners/{partner.id}",
            payload={"partner_id": partner.id, "submission_id": s.id, "action_label": "Review car"},
        )
    await db.commit()
    await db.refresh(s)
    return submission_out(s, _today())


@router.post("/{submission_id}/withdraw", response_model=CarSubmissionOut)
async def withdraw_submission(
    submission_id: int, partner: Partner = Depends(get_current_partner), db: AsyncSession = Depends(get_db)
):
    s = await _own(db, partner, submission_id, lock=True)
    if s.status not in OPEN:
        raise BadRequestError(title="Already decided", message="Your agency has already answered about this car.")
    s.status = "withdrawn"
    await db.commit()
    await db.refresh(s)
    return submission_out(s, _today())
