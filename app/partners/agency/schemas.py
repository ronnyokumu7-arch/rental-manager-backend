"""Request/response shapes for agency partner management."""
from datetime import date, datetime
from decimal import Decimal
from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator, model_validator

from app.core.phone import check_phone

MAX_AMOUNT = Decimal("10000000")  # 10M per entry: a sanity bound, not a business rule

PartnerAccountStatus = Literal["invited", "active", "suspended", "inactive"]
PayoutMethod = Literal["mpesa", "bank", "cash", "other"]


def _clean(value: Optional[str]) -> Optional[str]:
    if value is None:
        return None
    value = value.strip()
    return value or None


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


# ── Requests ─────────────────────────────────────────────────────────────────

class PartnerInviteIn(_Strict):
    full_name: str = Field(..., min_length=2, max_length=255)
    email: EmailStr
    phone_number: Optional[str] = Field(default=None, max_length=30)

    @field_validator("email")
    @classmethod
    def _lower(cls, value: str) -> str:
        return value.strip().lower()

    @field_validator("full_name", "phone_number")
    @classmethod
    def _strip(cls, value: Optional[str]) -> Optional[str]:
        return _clean(value)

    @field_validator("phone_number")
    @classmethod
    def _check_phones(cls, v):
        return check_phone(v)


class PartnerUpdateIn(_Strict):
    """Profile and payout details. Email has its own endpoint (it notifies)."""

    full_name: Optional[str] = Field(default=None, min_length=2, max_length=255)
    phone_number: Optional[str] = Field(default=None, max_length=30)
    id_number: Optional[str] = Field(default=None, max_length=50)
    mpesa_phone: Optional[str] = Field(default=None, max_length=50)
    bank_name: Optional[str] = Field(default=None, max_length=100)
    bank_account_number: Optional[str] = Field(default=None, max_length=100)
    bank_account_name: Optional[str] = Field(default=None, max_length=100)

    @field_validator("*")
    @classmethod
    def _strip(cls, value: Optional[str]) -> Optional[str]:
        return _clean(value)

    @field_validator("phone_number", "mpesa_phone")
    @classmethod
    def _check_phones(cls, v):
        return check_phone(v)


class PartnerEmailChangeIn(_Strict):
    email: EmailStr

    @field_validator("email")
    @classmethod
    def _lower(cls, value: str) -> str:
        return value.strip().lower()


class ReasonIn(_Strict):
    reason: str = Field(..., min_length=3, max_length=500)


class AgreementActivateIn(_Strict):
    starts_on: date
    notes: Optional[str] = Field(default=None, max_length=2000)


class AgreementEndIn(_Strict):
    ended_on: date
    reason: str = Field(..., min_length=3, max_length=500)


RateType = Literal["daily", "monthly"]


class _CarRate(_Strict):
    """A car's partner rate: per day (trip days) or per month (fixed), and for monthly
    cars what a personal-use day costs the partner (empty = 5% of the monthly amount)."""

    daily_rate: Decimal = Field(..., gt=0, le=MAX_AMOUNT, max_digits=10, decimal_places=2)
    rate_type: Optional[RateType] = None
    personal_rate: Optional[Decimal] = Field(default=None, gt=0, le=MAX_AMOUNT, max_digits=10, decimal_places=2)

    @model_validator(mode="after")
    def _personal_only_on_monthly(self):
        if self.personal_rate is not None and self.rate_type != "monthly":
            raise ValueError("A personal-use price only applies to cars on a monthly rate.")
        return self


class VehicleAssignIn(_CarRate):
    vehicle_id: int = Field(..., gt=0)
    rate_type: RateType = "daily"


class VehicleRateIn(_CarRate):
    """Leave ``rate_type`` out to keep the car's current one."""


class PayoutIn(_Strict):
    amount: Decimal = Field(..., gt=0, le=MAX_AMOUNT, max_digits=12, decimal_places=2)
    method: PayoutMethod
    reference: Optional[str] = Field(default=None, max_length=100)
    note: Optional[str] = Field(default=None, max_length=500)
    # Defaults to the current cycle. Must be the first day of one of the
    # partner's cycles.
    cycle_start: Optional[date] = None

    @field_validator("reference", "note")
    @classmethod
    def _strip(cls, value: Optional[str]) -> Optional[str]:
        return _clean(value)


class DeductionIn(_Strict):
    amount: Decimal = Field(..., gt=0, le=MAX_AMOUNT, max_digits=12, decimal_places=2)
    reason: str = Field(..., min_length=3, max_length=500)
    vehicle_id: Optional[int] = Field(default=None, gt=0)
    cycle_start: Optional[date] = None


# ── Responses ────────────────────────────────────────────────────────────────

class AgencyPartnerOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    full_name: str
    email: str
    phone_number: Optional[str]
    id_number: Optional[str]
    mpesa_phone: Optional[str]
    bank_name: Optional[str]
    bank_account_number: Optional[str]
    bank_account_name: Optional[str]
    email_verified: bool
    is_suspended: bool
    suspension_reason: Optional[str]
    last_login_at: Optional[datetime]
    invite_expires_at: Optional[datetime]
    created_at: datetime
    account_status: PartnerAccountStatus


class AgreementOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    status: Literal["active", "ended"]
    starts_on: date
    ended_on: Optional[date]
    payout_day: Optional[int]
    document_url: Optional[str]
    notes: Optional[str]
    end_reason: Optional[str]
    activated_at: datetime
    ended_at: Optional[datetime]
    lease_ends_on: Optional[date] = None  # None = open-ended


class AssignedVehicleOut(BaseModel):
    assignment_id: int
    vehicle_id: int
    make: str
    model: str
    year: int
    plate_number: str
    status: str
    daily_rate: Decimal
    assigned_at: datetime
    waiting_for_contract: bool = False  # assigned before the contract is signed; earns nothing yet
    rate_type: str = "daily"  # daily_rate is per month when "monthly"
    personal_rate: Optional[Decimal] = None  # monthly: what a personal-use day costs (agency price or 5% of monthly)
    personal_rate_set: bool = False  # the agency set its own price (else 5% of monthly)
    proposed_daily_rate: Optional[Decimal] = None  # a new rate waiting for the partner to sign an add-on
    proposed_rate_type: Optional[str] = None
    proposed_personal_rate: Optional[Decimal] = None


class CycleStatementOut(BaseModel):
    cycle_start: date
    cycle_end: date  # payday
    brought_forward: Decimal
    earned: Decimal
    earned_days: int
    earning_now: Decimal
    earning_now_days: int
    deductions: Decimal
    payouts: Decimal
    expected_payout: Decimal
    trips_without_rate: list[int]
    # Split by how the money was earned (earned = trip_earned + monthly_earned).
    trip_earned: Decimal = Decimal("0.00")
    trip_days: int = 0
    monthly_earned: Decimal = Decimal("0.00")
    monthly_earning_now: Decimal = Decimal("0.00")
    personal_use: Decimal = Decimal("0.00")  # personal-use charges, included in deductions


class LedgerEntryOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    entry_type: Literal["earning", "deduction", "payout"]
    amount: Decimal
    currency_code: str
    period_date: Optional[date]
    vehicle_id: Optional[int]
    trip_id: Optional[int]
    day_index: Optional[int]
    description: str
    payout_method: Optional[str]
    payout_reference: Optional[str]
    reverses_entry_id: Optional[int]
    reversed: bool = False
    trip_destination: Optional[str] = None  # earnings only; filled in by the list endpoint
    created_at: datetime
    created_by: Optional[int]


class LedgerCycleOut(BaseModel):
    start: date
    end: date  # payday; not included in the cycle
    current: bool


class LedgerVehicleOut(BaseModel):
    id: int
    plate_number: str


class LedgerFiltersOut(BaseModel):
    """What the agency can filter a partner's transactions by."""

    cycles: list[LedgerCycleOut]  # newest first
    vehicles: list[LedgerVehicleOut]


class PartnerListItemOut(BaseModel):
    id: int
    full_name: str
    email: str
    phone_number: Optional[str]
    account_status: PartnerAccountStatus
    agreement_status: Optional[Literal["active", "ended"]]
    agreement_starts_on: Optional[date]
    vehicle_count: int
    created_at: datetime


class PartnerDetailOut(BaseModel):
    partner: AgencyPartnerOut
    agreement: Optional[AgreementOut]
    vehicles: list[AssignedVehicleOut]
    statement: Optional[CycleStatementOut]
