"""New cars offered by partners: the shared rules and the shape both sides see.

draft → submitted → (changes_requested → submitted …) → approved | declined,
or withdrawn by the partner before a decision. Insurance and an inspection
report are required, a service record is optional; logbooks are not collected.
"""
from datetime import date, datetime
from typing import Literal, Optional

from pydantic import BaseModel, Field

from app.models.vehicles import MAX_SEATS
from app.partners.models import PartnerCarSubmission
from app.partners.portal.wording import car_name
from app.schemas.vehicle import BodyType

SubmissionStatus = Literal["draft", "submitted", "changes_requested", "approved", "declined", "withdrawn"]
EDITABLE = ("draft", "changes_requested")
OPEN = ("draft", "submitted", "changes_requested")
MAX_OPEN_PER_PARTNER = 5
MIN_YEAR = 1980


def clean_text(value: Optional[str]) -> Optional[str]:
    return " ".join((value or "").split()) or None


def clean_plate(value: str) -> str:
    """'kaa  123a' → 'KAA 123A'."""
    return " ".join(value.upper().split())


def plate_key(value: str) -> str:
    """For comparing plates: no spaces, upper case."""
    return "".join(value.upper().split())


def missing_items(s: PartnerCarSubmission, today: date) -> list[str]:
    """What still has to be filled in before the car can be sent for review."""
    missing = []
    if not s.body_type:
        missing.append("Body type")
    if not s.seats:
        missing.append("Number of seats")
    if not s.rate_type:
        missing.append("How you want to be paid")
    if s.current_mileage is None:
        missing.append("Mileage now")
    if not s.insurance_number:
        missing.append("Insurance policy number")
    if s.insurance_expiry is None:
        missing.append("Insurance expiry date")
    elif s.insurance_expiry <= today:
        missing.append("Insurance that hasn't expired")
    if not s.insurance_doc:
        missing.append("Insurance document")
    if not s.inspection_doc:
        missing.append("Inspection report")
    return missing


class CarSubmissionOut(BaseModel):
    id: int
    status: SubmissionStatus
    make: str
    model: str
    year: int
    plate_number: str
    car_name: Optional[str]
    current_mileage: Optional[int]
    insurance_number: Optional[str]
    insurance_expiry: Optional[date]
    has_insurance_doc: bool
    has_inspection_doc: bool
    has_service_doc: bool
    next_service_km: Optional[int]
    body_type: Optional[str]
    seats: Optional[int]
    rate_type: Optional[str]
    features: list[str]
    partner_note: Optional[str]
    agency_note: Optional[str]
    missing: list[str]
    submitted_at: Optional[datetime]
    decided_at: Optional[datetime]
    created_at: datetime
    vehicle_id: Optional[int]


def submission_out(s: PartnerCarSubmission, today: date) -> CarSubmissionOut:
    return CarSubmissionOut(
        id=s.id,
        status=s.status,
        make=s.make,
        model=s.model,
        year=s.year,
        plate_number=s.plate_number,
        car_name=car_name(s.make, s.model, s.year),
        current_mileage=s.current_mileage,
        insurance_number=s.insurance_number,
        insurance_expiry=s.insurance_expiry,
        has_insurance_doc=bool(s.insurance_doc),
        has_inspection_doc=bool(s.inspection_doc),
        has_service_doc=bool(s.service_doc),
        next_service_km=s.next_service_km,
        body_type=s.body_type,
        seats=s.seats,
        rate_type=s.rate_type,
        features=list(s.features or []),
        partner_note=s.partner_note,
        agency_note=s.agency_note,
        missing=missing_items(s, today) if s.status in EDITABLE else [],
        submitted_at=s.submitted_at,
        decided_at=s.decided_at,
        created_at=s.created_at,
        vehicle_id=s.vehicle_id,
    )


class _CarFields(BaseModel):
    model_config = {"extra": "forbid"}

    current_mileage: Optional[int] = Field(default=None, ge=0, le=2_000_000)
    insurance_number: Optional[str] = Field(default=None, max_length=100)
    insurance_expiry: Optional[date] = None
    next_service_km: Optional[int] = Field(default=None, ge=0, le=5_000_000)
    body_type: Optional[BodyType] = None
    seats: Optional[int] = Field(default=None, ge=1, le=MAX_SEATS)
    rate_type: Optional[Literal["daily", "monthly"]] = None  # how the partner wants to be paid
    features: Optional[list[str]] = Field(default=None, max_length=30)
    note: Optional[str] = Field(default=None, max_length=500)


class CarSubmissionCreateIn(_CarFields):
    make: str = Field(min_length=1, max_length=100)
    model: str = Field(min_length=1, max_length=100)
    year: int = Field(ge=MIN_YEAR, le=2100)
    plate_number: str = Field(min_length=2, max_length=50)


class CarSubmissionUpdateIn(_CarFields):
    make: Optional[str] = Field(default=None, min_length=1, max_length=100)
    model: Optional[str] = Field(default=None, min_length=1, max_length=100)
    year: Optional[int] = Field(default=None, ge=MIN_YEAR, le=2100)
    plate_number: Optional[str] = Field(default=None, min_length=2, max_length=50)
