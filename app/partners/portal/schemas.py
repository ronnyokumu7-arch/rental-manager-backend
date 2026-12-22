"""What the partner portal returns. Allow-lists only: a field reaches a partner
only if it is named here. Never: client details, the agency's client price,
booking references, agency notes, or which staff member did what."""
from datetime import date, datetime
from decimal import Decimal
from typing import Literal, Optional

from pydantic import BaseModel, Field

from app.partners.agency.schemas import CycleStatementOut

CarState = Literal["on_trip", "available", "in_service", "not_ready", "retired"]


class PortalAgencyOut(BaseModel):
    name: str
    phone: Optional[str]
    email: Optional[str]


class PortalAgreementOut(BaseModel):
    status: Literal["active", "ended"]
    starts_on: date
    ended_on: Optional[date]
    payout_day: Optional[int]
    lease_ends_on: Optional[date] = None  # None = open-ended


class PortalSummaryOut(BaseModel):
    agency: PortalAgencyOut
    agreement: Optional[PortalAgreementOut]
    statement: Optional[CycleStatementOut]
    cars_total: int
    cars_on_trip: int
    earned_total: Decimal  # every kept earning since the partnership began
    # How the partner's current cars are paid, so screens show only what fits.
    daily_cars: int = 0
    monthly_cars: int = 0
    monthly_pay: Decimal = Decimal("0.00")  # the fixed pay of all monthly cars, per month


class PortalRunningTripOut(BaseModel):
    destination: Optional[str]
    started_at: datetime
    due_back_at: Optional[datetime]


class PortalCarOut(BaseModel):
    vehicle_id: int
    make: str
    model: str
    year: int
    plate_number: str
    state: CarState
    daily_rate: Decimal  # what the partner earns per day, never the client price
    with_partner_since: datetime
    waiting_for_contract: bool = False  # earns once the partnership contract (or an add-on) is signed
    rate_type: str = "daily"  # daily_rate is per month when "monthly"
    personal_rate: Optional[Decimal] = None  # monthly: what a personal-use day costs you
    proposed_daily_rate: Optional[Decimal] = None  # a new rate in an add-on waiting for signatures
    proposed_rate_type: Optional[str] = None
    current_trip: Optional[PortalRunningTripOut]
    earned_this_cycle: Decimal
    earned_total: Decimal
    trips_total: int


class PortalTripOut(BaseModel):
    id: int
    vehicle_id: Optional[int]
    plate_number: Optional[str]  # None once the car is no longer with the partner
    car_name: Optional[str]
    destination: Optional[str]
    status: Literal["active", "completed", "cancelled"]
    started_at: datetime
    due_back_at: Optional[datetime]
    ended_at: Optional[datetime]
    ended_early: bool
    end_note: Optional[str]  # plain-English reason when it ended early
    rate: Optional[Decimal]
    rate_type: Literal["daily", "monthly"] = "daily"  # monthly: covered by the car's monthly pay
    days_earned: int
    earned: Decimal


class PortalPayoutDetailsOut(BaseModel):
    """Where the agency sends the partner's money. Read-only in the portal:
    only the agency changes it, so a stolen login can't redirect payouts."""

    mpesa_phone: Optional[str]
    bank_name: Optional[str]
    bank_account_name: Optional[str]
    bank_account_last4: Optional[str]  # the full number is never sent


class PortalEntryOut(BaseModel):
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
    reversed: bool
    trip_destination: Optional[str]
    created_at: datetime


ServiceStatus = Literal["due", "soon", "ok", "unknown"]
InsuranceStatus = Literal["missing", "expired", "expiring", "ok"]
DocumentKind = Literal["insurance", "inspection", "service"]


class PortalCarDetailOut(BaseModel):
    """One car, for its owner. Never the client price or agency notes."""

    vehicle_id: int
    make: str
    model: str
    year: int
    plate_number: str
    state: CarState
    daily_rate: Decimal  # what the partner earns per day
    with_partner_since: datetime
    waiting_for_contract: bool = False
    rate_type: str = "daily"
    personal_rate: Optional[Decimal] = None
    proposed_daily_rate: Optional[Decimal] = None
    proposed_rate_type: Optional[str] = None
    current_mileage: int
    next_service_km: Optional[int]
    service_status: ServiceStatus
    insurance_number: Optional[str]
    insurance_expiry: Optional[datetime]
    insurance_status: InsuranceStatus
    has_insurance_doc: bool
    has_inspection_doc: bool
    has_service_doc: bool
    features: list[str]
    body_type: Optional[str] = None  # set by the agency
    seats: Optional[int] = None


class PortalCarUpdateIn(BaseModel):
    """What a partner may change on their own car. Identity stays with the agency."""

    model_config = {"extra": "forbid"}

    insurance_number: Optional[str] = Field(default=None, max_length=100)
    insurance_expiry: Optional[date] = None
    next_service_km: Optional[int] = Field(default=None, ge=0, le=5_000_000)
    features: Optional[list[str]] = Field(default=None, max_length=30)


TimeOffKind = Literal["personal", "service"]
TimeOffStatus = Literal["pending", "approved", "declined", "cancelled"]


class PortalTimeOffIn(BaseModel):
    model_config = {"extra": "forbid"}

    vehicle_id: int
    kind: TimeOffKind
    starts_on: date
    ends_on: date
    note: Optional[str] = Field(default=None, max_length=500)


class PortalTimeOffOut(BaseModel):
    id: int
    vehicle_id: int
    plate_number: Optional[str]  # None once the car is no longer the partner's
    car_name: Optional[str]
    kind: TimeOffKind
    starts_on: date
    ends_on: date
    days: int
    note: Optional[str]
    status: TimeOffStatus
    agency_note: Optional[str]
    decided_at: Optional[datetime]
    created_at: datetime
    # Personal use of a monthly-rate car: what these days cost (taken from your pay).
    cost: Optional[Decimal] = None
