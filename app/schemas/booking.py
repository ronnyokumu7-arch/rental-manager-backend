# app/schemas/booking.py

from datetime import datetime
from decimal import Decimal
from typing import Optional, Dict, Any, List
from pydantic import BaseModel, Field, model_validator
from app.companies.schemas import CompanyOrderNumber, CompanyPerson
from app.core.money import WholeMoney
from app.models.bookings import BookingStatus, CancellationReason, EarlyEndReason

# 💡 Import nested schemas so Pydantic serializes joined relations
from app.schemas.client import ClientOut
from app.schemas.vehicle import VehicleOut
from app.schemas.driver import DriverOut


class BookingBase(BaseModel):
    """
    ✅ CONTRACT v2: the exact pair (pickup_at / scheduled_return_at) is the
    primary input. The legacy pair (start_date / end_date) is accepted as a
    fallback alias during frontend migration. All optional → factory applies
    defaults (pickup = now, return = pickup + 1 day).
    ✅ Money fields removed: the server is the only source of truth for price.
    """
    client_id: int
    vehicle_id: int

    # Legacy alias pair (optional now; factory falls back to it, then defaults)
    start_date: Optional[datetime] = None
    end_date: Optional[datetime] = None

    destination: Optional[str] = Field(default=None, max_length=255)
    pickup_location: Optional[str] = Field(default=None, max_length=255)
    return_location: Optional[str] = Field(default=None, max_length=255)

    currency_code: str = Field(default="KES", min_length=3, max_length=3)

    # ✅ MILESTONE 1: Service type + exact times (primary input)
    service_type: str = "selfdrive"
    is_historical: bool = False
    pickup_at: Optional[datetime] = None
    scheduled_return_at: Optional[datetime] = None
    actual_return_at: Optional[datetime] = None

    # ✅ MILESTONE 2: Staff driver assignment (validated tenant-side)
    driver_id: Optional[int] = None

    # ✅ MILESTONE 2: Airport Transfer add-ons
    toll_fees: WholeMoney = Field(default=0.00, ge=0, decimal_places=2)
    parking_fees: WholeMoney = Field(default=0.00, ge=0, decimal_places=2)
    delivery_fee: WholeMoney = Field(default=0.00, ge=0, decimal_places=2)  # NEW

    # ✅ MILESTONE 3: Service-specific details (JSON)
    service_details: Optional[Dict[str, Any]] = Field(default=None)

    # A company pays (app/companies/booking.py): client_id is then its staff member who travels.
    company_id: Optional[int] = None
    company_order_number: CompanyOrderNumber = None
    company_approved_by: CompanyPerson = None

    @model_validator(mode="after")
    def check_dates(self):
        # ✅ STRICT: equality now rejected here (DB constraint is strict;
        # previously this mismatch produced 500s instead of 422s)
        if self.start_date is not None and self.end_date is not None:
            if self.end_date <= self.start_date:
                raise ValueError("end_date must be strictly after start_date")
        return self


class BookingCreate(BookingBase):
    pass


class BookingUpdate(BaseModel):
    """
    ✅ SECURITY: no status field.
    Schedule and vehicle changes are allowed here. The server recalculates the
    booking price when dates, vehicle, service type, or service details change.
    """
    vehicle_id: Optional[int] = None
    client_id: Optional[int] = None
    service_type: Optional[str] = None
    pickup_at: Optional[datetime] = None
    scheduled_return_at: Optional[datetime] = None
    destination: Optional[str] = Field(default=None, max_length=255)
    pickup_location: Optional[str] = Field(default=None, max_length=255)
    return_location: Optional[str] = Field(default=None, max_length=255)
    driver_id: Optional[int] = None
    service_details: Optional[Dict[str, Any]] = None
    # Extras in the price. Tolls and parking change here on self-drive and airport transfers.
    delivery_fee: Optional[WholeMoney] = Field(default=None, ge=0, le=100_000_000)
    toll_fees: Optional[WholeMoney] = Field(default=None, ge=0, le=100_000_000)
    parking_fees: Optional[WholeMoney] = Field(default=None, ge=0, le=100_000_000)
    # Staff notes; never shown to the client.
    notes: Optional[str] = Field(default=None, max_length=2000)
    # On a trip a company pays for. Who pays itself can't change.
    company_order_number: CompanyOrderNumber = None
    company_approved_by: CompanyPerson = None
    # A mistyped reading fixed (km on the dashboard).
    pickup_mileage: Optional[int] = Field(default=None, ge=0, le=5_000_000)
    return_mileage: Optional[int] = Field(default=None, ge=0, le=5_000_000)
    # Another car or driver: True takes its rate. Left out: the agreed price stays.
    use_new_rate: Optional[bool] = None
    # Needed when the edit leaves the client overpaid (0 = no refund).
    refund: Optional[Decimal] = Field(default=None, ge=0, decimal_places=2)


class CancelBookingPayload(BaseModel):
    reason: CancellationReason = Field(
        ..., description="client_cancelled | agency_cancelled | no_show | expired_unpaid",
    )
    note: Optional[str] = Field(default=None, max_length=500)
    # What the client pays for cancelling. Left out: the agency's rule decides.
    fee: Optional[WholeMoney] = Field(default=None, ge=0, decimal_places=2)
    # How much of any overpayment goes back to the client (0 = no refund).
    # Required when the client paid more than the fee.
    refund: Optional[Decimal] = Field(default=None, ge=0, decimal_places=2)


class EndTripEarlyPayload(BaseModel):
    """End a running trip early. The reason is required: vehicle_fault changes
    how a partner's car earns for the last, unfinished day."""
    reason: EarlyEndReason
    note: Optional[str] = Field(default=None, max_length=500)

    @model_validator(mode="after")
    def _other_needs_note(self):
        self.note = (self.note or "").strip() or None
        if self.reason == EarlyEndReason.other and not self.note:
            raise ValueError("Add a note explaining why the trip is ending early.")
        return self


# ✅ NEW: Payload for activating a booking with an optional handover bypass
class ActivateBookingPayload(BaseModel):
    """
    Optional payload to allow bypassing the handover checklist on trip start.
    bypass_handover defaults to False so existing calls without a body keep working.
    """
    bypass_handover: bool = False
    # Odometer at pickup (km). Left out: the car's last reading is used.
    pickup_mileage: Optional[int] = Field(default=None, ge=0, le=5_000_000)


class BookingListMoney(BaseModel):
    """What the lists show (app/services/booking_money.py, the same sums as the booking
    page): the price after any invoice discount, without the refundable deposit."""
    charged: Decimal
    deposit: Decimal
    client_owes: Decimal
    refund_owed: Decimal
    state: str  # refund_owed, unpaid, partly_paid, paid or nothing_due


class BookingOut(BaseModel):
    id: int
    tenant_id: int
    booking_number: Optional[str] = None
    client_id: int
    # The company that pays, if any (client_ fields are then the person who travels).
    company_id: Optional[int] = None
    company_name: Optional[str] = None
    company_order_number: Optional[str] = None
    company_approved_by: Optional[str] = None
    vehicle_id: int
    destination: Optional[str] = None
    pickup_location: Optional[str] = None
    return_location: Optional[str] = None
    start_date: datetime
    end_date: datetime
    original_end_date: Optional[datetime] = None
    daily_rate: Optional[Decimal] = None
    total_amount: Decimal
    currency_code: str
    status: BookingStatus
    is_archived: bool = False
    archived_at: Optional[datetime] = None
    created_at: datetime
    updated_at: datetime

    service_type: str
    pickup_at: Optional[datetime] = None
    scheduled_return_at: Optional[datetime] = None
    actual_return_at: Optional[datetime] = None

    pricing_day_hours: Optional[int] = None
    pricing_grace_minutes: Optional[int] = None
    pricing_overtime_hourly_rate: Optional[Decimal] = None

    billable_days: Optional[int] = None
    computed_total: Optional[Decimal] = None
    manually_adjusted: bool = False
    price_note: Optional[str] = None

    toll_fees: Decimal = Field(default=0.00, ge=0, decimal_places=2)
    parking_fees: Decimal = Field(default=0.00, ge=0, decimal_places=2)
    delivery_fee: Decimal = Field(default=0.00, ge=0, decimal_places=2)  # NEW

    cancellation_reason: Optional[CancellationReason] = None
    early_end_reason: Optional[EarlyEndReason] = None
    cancelled_at: Optional[datetime] = None
    cancelled_by: Optional[int] = None

    driver_id: Optional[int] = None

    # Close-out: deposit asked, odometer readings, check-in.
    deposit_amount: Decimal = Decimal("0")
    pickup_mileage: Optional[int] = None
    return_mileage: Optional[int] = None
    checked_in_at: Optional[datetime] = None
    notes: Optional[str] = None

    client_provided_driver: bool = False
    client_driver_name: Optional[str] = None
    client_driver_phone: Optional[str] = None

    service_details: Optional[Dict[str, Any]] = None

    client: Optional[ClientOut] = None
    vehicle: Optional[VehicleOut] = None
    driver: Optional[DriverOut] = None

    client_name: Optional[str] = None
    client_phone: Optional[str] = None
    vehicle_plate: Optional[str] = None
    vehicle_name: Optional[str] = None

    # Lists only, worked out fresh for each page (never cached): booking_money.
    money: Optional[BookingListMoney] = None

    model_config = {"from_attributes": True}


# ✅ Unified Quote Request (times optional → factory defaults now / +1d)
class BookingQuote(BaseModel):
    vehicle_id: int
    pickup_at: Optional[datetime] = None
    return_at: Optional[datetime] = None
    actual_return_at: Optional[datetime] = None
    is_historical: bool = False
    service_type: str = "selfdrive"
    driver_id: Optional[int] = None
    toll_fees: WholeMoney = Field(default=0.00, ge=0, decimal_places=2)
    parking_fees: WholeMoney = Field(default=0.00, ge=0, decimal_places=2)
    delivery_fee: WholeMoney = Field(default=0.00, ge=0, decimal_places=2)  # NEW
    service_details: Optional[Dict[str, Any]] = None
    # ✅ daily_rate_override REMOVED — rates come only from vehicle/driver config.


# ✅ CHANGE PAYLOAD (extend / reduce / reschedule — factory classifies)
class ChangeBookingPayload(BaseModel):
    new_pickup_at: Optional[datetime] = None
    new_return_at: Optional[datetime] = None
    note: Optional[str] = Field(default=None, max_length=500)
    # How much of any overpayment goes back to the client (0 = no refund).
    # Required when the change leaves the client overpaid.
    refund: Optional[Decimal] = Field(default=None, ge=0, decimal_places=2)

    @model_validator(mode="after")
    def check_something(self):
        if self.new_pickup_at is None and self.new_return_at is None:
            raise ValueError("Provide new_pickup_at and/or new_return_at")
        return self


# ✅ LEGACY (kept for existing extension endpoint compatibility)
class ExtendBookingPayload(BaseModel):
    new_end_date: datetime = Field(..., description="Must be after the current end_date")
    extension_reason: Optional[str] = Field(default=None, max_length=500)


# =============================================================================
# ✅ QUOTE RESPONSE CONTRACT (what the frontend renders verbatim)
# =============================================================================
class QuoteLineOut(BaseModel):
    description: str
    quantity: str
    amount: Decimal


class ChauffeurRatesOut(BaseModel):
    car_rate: Decimal
    car_rate_file: Decimal
    driver_rate: Decimal
    overtime_rate: Optional[Decimal] = None
    night_rate: Optional[Decimal] = None


class BookingQuoteOut(BaseModel):
    service_type: str
    pickup_at: str            # platform ISO with offset — render as-is
    scheduled_return_at: str
    billable_days: Optional[int] = None
    daily_rate: Optional[Decimal] = None
    lines: List[QuoteLineOut] = []
    total: Decimal
    currency_code: str
    # A chauffeur booking's rates per day: the car rate agreed, the car's rate on
    # file and the driver fee (services/chauffeur.py). None for other services.
    rates: Optional[ChauffeurRatesOut] = None


class ChangeSideOut(BaseModel):
    pickup_at: str
    scheduled_return_at: str
    billable_days: Optional[int] = None
    total: Decimal
    lines: List[QuoteLineOut] = []


class ChangeMoneyOut(BaseModel):
    """The booking's money after the change (same rules as the booking page)."""
    kept: Decimal              # what the client has paid, less refunds
    charged_before: Decimal
    charged_after: Decimal
    overpaid: Decimal = Decimal(0)  # most that could go back; the agency chooses
    refund_owed: Decimal       # same as overpaid (kept for older screens)
    client_owes: Decimal       # still to collect after the change


class ChangeQuoteOut(BaseModel):
    kind: str                 # extend | reduce | reschedule
    current: ChangeSideOut
    new: ChangeSideOut
    delta_days: int
    delta_amount: Decimal
    direction: str            # charge | credit | none
    new_total: Decimal
    currency_code: str
    money: Optional[ChangeMoneyOut] = None
    # "resign": the client signed, so the signed version is kept and they sign again
    # "updates": not signed yet, the contract simply shows the new dates
    contract: Optional[str] = None


class RateChoiceOut(BaseModel):
    """Another car or driver with another rate: keep the agreed price, or take the new rate."""
    agreed_rate: Decimal
    new_rate: Decimal
    agreed_total: Decimal
    new_total: Decimal


class EditQuoteOut(BaseModel):
    """What an edit would do. Nothing is saved."""
    changed: List[str]
    price_before: Decimal
    price_after: Decimal
    delta_amount: Decimal
    days_before: Optional[int] = None
    days_after: Optional[int] = None
    currency_code: str
    rate_choice: Optional[RateChoiceOut] = None
    money: ChangeMoneyOut
    # "resign": signed version kept, client signs again · "updates": not signed yet,
    # shows the new details · "kept": stays as signed
    contract: Optional[str] = None
