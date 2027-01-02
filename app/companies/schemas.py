"""What the company screens send and receive."""
from datetime import date, datetime
from typing import Annotated, Optional

from email_validator import EmailNotValidError, validate_email
from pydantic import BaseModel, BeforeValidator, Field, field_validator

from app.companies.countries import DEFAULT_COUNTRY, rules_for
from app.core.phone import check_phone
from app.core.standard_text import tax_pin


def _tidy(v):
    return (" ".join(v.split()) or None) if isinstance(v, str) else v


# On a company's trip: its own order number (LPO), and who there approved it.
CompanyOrderNumber = Annotated[Optional[str], BeforeValidator(_tidy), Field(max_length=60)]
CompanyPerson = Annotated[Optional[str], BeforeValidator(_tidy), Field(max_length=150)]


def _email(v):
    v = (v or "").strip().lower()
    if not v:
        return None
    try:
        validate_email(v, check_deliverability=False)
    except EmailNotValidError:
        raise ValueError("Enter a full email address, like info@company.co.ke.")
    return v


class ContactIn(BaseModel):
    full_name: str = Field(..., min_length=1, max_length=255)
    job_title: Optional[str] = Field(None, max_length=120)
    phone: Optional[str] = Field(None, max_length=50)
    email: Optional[str] = Field(None, max_length=255)

    @field_validator("full_name", "job_title", mode="before")
    @classmethod
    def _text(cls, v):
        return _tidy(v) or ""

    @field_validator("phone")
    @classmethod
    def _phone(cls, v):
        return check_phone(v)

    @field_validator("email")
    @classmethod
    def _mail(cls, v):
        return _email(v)


class CompanyUpdate(BaseModel):
    """Only the fields sent are changed. A contact sent as null is removed."""
    name: Optional[str] = Field(None, max_length=200)
    trading_name: Optional[str] = Field(None, max_length=200)
    company_type: Optional[str] = Field(None, max_length=30)
    registration_number: Optional[str] = Field(None, max_length=60)
    tax_id: Optional[str] = Field(None, max_length=30)
    address: Optional[str] = Field(None, max_length=500)
    phone: Optional[str] = Field(None, max_length=50)
    email: Optional[str] = Field(None, max_length=255)
    website: Optional[str] = Field(None, max_length=255)
    notes: Optional[str] = Field(None, max_length=2000)
    admin: Optional[ContactIn] = None
    finance: Optional[ContactIn] = None
    signatory: Optional[ContactIn] = None

    @field_validator("name", "trading_name", "address", "website", "registration_number", mode="before")
    @classmethod
    def _text(cls, v):
        return _tidy(v)

    @field_validator("company_type")
    @classmethod
    def _type(cls, v):
        if not v:
            return None
        if v not in rules_for(DEFAULT_COUNTRY).types:
            raise ValueError("Choose a company type from the list.")
        return v

    @field_validator("tax_id")
    @classmethod
    def _tax_id(cls, v):
        rules, v = rules_for(DEFAULT_COUNTRY), tax_pin(v)
        if v and not rules.tax_id_ok(v):
            raise ValueError(rules.tax_id_hint)
        return v

    @field_validator("phone")
    @classmethod
    def _phone(cls, v):
        return check_phone(v)

    @field_validator("email")
    @classmethod
    def _mail(cls, v):
        return _email(v)


class CompanyCreate(CompanyUpdate):
    name: str = Field(..., min_length=1, max_length=200)


class ReasonIn(BaseModel):
    reason: str = Field(..., min_length=3, max_length=500)

    @field_validator("reason", mode="before")
    @classmethod
    def _text(cls, v):
        return _tidy(v) or ""


class MemberLink(BaseModel):
    client_id: int
    work_email: Optional[str] = Field(None, max_length=255)

    @field_validator("work_email")
    @classmethod
    def _mail(cls, v):
        return _email(v)


class MemberEmail(BaseModel):
    work_email: Optional[str] = Field(None, max_length=255)

    @field_validator("work_email")
    @classmethod
    def _mail(cls, v):
        return _email(v)


class ContactOut(ContactIn):
    model_config = {"from_attributes": True}


class DocumentOut(BaseModel):
    kind: str
    label: str
    required: bool
    url: Optional[str] = None
    file_name: Optional[str] = None
    content_type: Optional[str] = None
    uploaded_at: Optional[datetime] = None


class MissingItem(BaseModel):
    key: str
    # Where on the company's page it is fixed: details, contacts, documents or email.
    section: str
    label: str


class CompanyListItem(BaseModel):
    id: int
    name: str
    trading_name: Optional[str]
    company_type: Optional[str]
    type_label: Optional[str]
    tax_id: Optional[str]
    registration_number: Optional[str]
    phone: Optional[str]
    email: Optional[str]
    status: str
    status_reason: Optional[str]
    is_archived: bool
    admin: Optional[ContactOut]
    staff_count: int
    missing_count: int
    # Covered by signed company terms, so its trips can start.
    terms_signed: bool = False
    created_at: datetime


class CompanyOut(CompanyListItem):
    country: str
    address: Optional[str]
    website: Optional[str]
    notes: Optional[str]
    finance: Optional[ContactOut]
    signatory: Optional[ContactOut]
    documents: list[DocumentOut]
    missing: list[MissingItem]
    free_emails: list[str]
    free_email_allowed: bool
    free_email_reason: Optional[str]
    approved_at: Optional[datetime]


class MemberOut(BaseModel):
    id: int
    client_id: int
    full_name: str
    phone: Optional[str]
    work_email: Optional[str]
    joined_at: datetime
    left_at: Optional[datetime]
    client_status: str
    verification_status: str
    is_invited: bool
    invite_expires_at: Optional[datetime]
    dl_expiry: Optional[date]
    client_archived: bool


class ClientCompanyOut(BaseModel):
    """The company a client drives for now (null when none)."""
    company_id: int
    name: str
    status: str
    work_email: Optional[str]


class DocumentOption(BaseModel):
    kind: str
    label: str


class TypeOption(BaseModel):
    value: str
    label: str
    needs_registration_number: bool
    documents: list[DocumentOption]


class CompanyOptions(BaseModel):
    country: str
    tax_id_label: str
    tax_id_hint: str
    registration_label: str
    types: list[TypeOption]


# ─── Trips the company pays for ─────────────────────────────────────────────

class CompanyOwingOut(BaseModel):
    company_id: int
    company_name: str
    owed: float
    overdue: float


class CompanyTripOut(BaseModel):
    booking_id: int
    booking_number: Optional[str]
    client_id: int
    driver_name: str
    vehicle_name: str
    vehicle_plate: Optional[str]
    pickup_at: datetime
    return_at: datetime
    status: str
    service_type: str
    order_number: Optional[str]
    approved_by: Optional[str]
    currency_code: str
    billed: float
    owed: float


class CompanyAccountOut(BaseModel):
    """Everything invoiced, like a client's own page; deposits: the refundable part of it."""
    billed: float
    deposits: float
    paid: float
    owed: float
    overdue: float
    trips_completed: int
    trips_active: int
    trips_upcoming: int
    trips: list[CompanyTripOut]
