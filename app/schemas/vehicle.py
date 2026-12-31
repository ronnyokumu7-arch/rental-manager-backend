from datetime import datetime
from decimal import Decimal
from typing import Literal, Optional, List
from pydantic import BaseModel, Field, field_validator, ConfigDict
from app.core.money import without_cents
from app.models.vehicles import MAX_SEATS, VehicleStatus

# Every price on a car. Checked when it's typed, never when an older car is read.
PRICE_FIELDS = (
    "daily_rate", "deposit_amount", "excess_amount", "airport_transfer_base_rate", "wedding_base_rate",
    "monthly_rate", "chauffeur_daily_rate",
)

# Must match app.services.contract_terms.COVERS.
InsuranceCover = Literal["comprehensive", "third_party_fire_theft", "third_party_only"]

# Must match app.models.vehicles.BODY_TYPES (checked in tests).
BodyType = Literal[
    "hatchback", "sedan", "station_wagon", "mid_suv", "suv",
    "pickup", "van", "minibus", "coupe", "convertible",
]


# Must match app.models.vehicles.TRANSMISSIONS / FUEL_TYPES (checked in tests).
Transmission = Literal["automatic", "manual"]
FuelType = Literal["petrol", "diesel", "hybrid", "electric"]


class VehicleBase(BaseModel):
    """
    Base schema for Agency-managed vehicles.
    daily_rate = What the AGENCY charges the CLIENT.
    """
    make: str = Field(..., min_length=1, max_length=100)
    model: str = Field(..., min_length=1, max_length=100)
    year: int = Field(..., ge=1900, le=datetime.now().year + 1)
    plate_number: str = Field(..., min_length=1, max_length=50)
    vin: Optional[str] = Field(default=None, max_length=50)
    body_type: Optional[BodyType] = None
    seats: Optional[int] = Field(default=None, ge=1, le=MAX_SEATS)
    
    # ✅ AGENCY PRICING: What the end-client pays per day.
    daily_rate: Decimal = Field(..., ge=0, decimal_places=2)
    # Security deposit the client pays for this car (0 = none). Bookings copy it.
    deposit_amount: Decimal = Field(default=Decimal("0"), ge=0, le=100_000_000, decimal_places=2)
    
    current_mileage: int = Field(default=0, ge=0)
    next_service_km: Optional[int] = Field(default=None, ge=0)
    
    # ✅ Optional: Shouldn't block onboarding, required for activation later
    insurance_number: Optional[str] = Field(default=None, max_length=100)
    insurance_expiry: Optional[datetime] = None
    # The car's own cover, used in the contract's Insurance Excess clause. The
    # excess is a fixed amount, or a percentage of the claim (excess_amount is
    # then its minimum). Both empty = no excess clause.
    insurance_company: Optional[str] = Field(default=None, max_length=120)
    insurance_cover: Optional[InsuranceCover] = None
    excess_amount: Optional[Decimal] = Field(default=None, ge=0, le=100_000_000, decimal_places=2)
    excess_percent: Optional[Decimal] = Field(default=None, gt=0, le=100, decimal_places=2)
    inspection_doc: Optional[str] = None
    
    notes: Optional[str] = None

    # ✅ MILESTONE 2: Airport Transfer Support
    supports_airport_transfer: bool = Field(default=False)
    airport_transfer_base_rate: Optional[Decimal] = Field(default=None, ge=0, decimal_places=2)

    # ✅ MILESTONE 3: Wedding Car Hire Support
    supports_wedding_service: bool = Field(default=False)
    wedding_base_rate: Optional[Decimal] = Field(default=None, ge=0, decimal_places=2)

    # ✅ NEW: Vehicle Features/Equipment List
    features: Optional[List[str]] = Field(default=None, description="List of available features/equipment")

    # Agency website: gearbox, fuel, monthly and with-driver prices, and whether it's listed.
    transmission: Optional[Transmission] = None
    fuel_type: Optional[FuelType] = None
    monthly_rate: Optional[Decimal] = Field(default=None, gt=0, le=100_000_000, decimal_places=2)
    chauffeur_daily_rate: Optional[Decimal] = Field(default=None, gt=0, le=100_000_000, decimal_places=2)
    show_on_website: bool = True

    @field_validator("plate_number")
    @classmethod
    def normalize_plate_number(cls, v: str) -> str:
        if v is None: return ""
        return v.strip().upper()

    @field_validator("vin")
    @classmethod
    def normalize_vin(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        return v.strip().upper()

    @field_validator("insurance_company")
    @classmethod
    def blank_insurer_is_none(cls, v: Optional[str]) -> Optional[str]:
        return (v or "").strip() or None


class VehicleCreate(VehicleBase):
    # Every new car is classified when it's added.
    body_type: BodyType
    seats: int = Field(..., ge=1, le=MAX_SEATS)

    @field_validator(*PRICE_FIELDS)
    @classmethod
    def whole_shillings(cls, v):
        return without_cents(v)


class VehicleUpdate(BaseModel):
    """
    ✅ Full update schema for agency vehicles.
    Agencies can update everything (except status/docs which are handled separately).
    """
    make: Optional[str] = Field(default=None, min_length=1, max_length=100)
    model: Optional[str] = Field(default=None, min_length=1, max_length=100)
    year: Optional[int] = Field(default=None, ge=1900, le=datetime.now().year + 1)
    plate_number: Optional[str] = Field(default=None, min_length=1, max_length=50)
    vin: Optional[str] = Field(default=None, max_length=50)
    body_type: Optional[BodyType] = None
    seats: Optional[int] = Field(default=None, ge=1, le=MAX_SEATS)
    daily_rate: Optional[Decimal] = Field(default=None, ge=0, decimal_places=2)
    deposit_amount: Optional[Decimal] = Field(default=None, ge=0, le=100_000_000, decimal_places=2)
    current_mileage: Optional[int] = Field(default=None, ge=0)
    next_service_km: Optional[int] = Field(default=None, ge=0)
    insurance_number: Optional[str] = Field(default=None, max_length=100)
    insurance_expiry: Optional[datetime] = None
    # The car's own cover, used in the contract's Insurance Excess clause. The
    # excess is a fixed amount, or a percentage of the claim (excess_amount is
    # then its minimum). Both empty = no excess clause.
    insurance_company: Optional[str] = Field(default=None, max_length=120)
    insurance_cover: Optional[InsuranceCover] = None
    excess_amount: Optional[Decimal] = Field(default=None, ge=0, le=100_000_000, decimal_places=2)
    excess_percent: Optional[Decimal] = Field(default=None, gt=0, le=100, decimal_places=2)
    inspection_doc: Optional[str] = None
    notes: Optional[str] = None

    supports_airport_transfer: Optional[bool] = None
    airport_transfer_base_rate: Optional[Decimal] = Field(default=None, ge=0, decimal_places=2)
    supports_wedding_service: Optional[bool] = None
    wedding_base_rate: Optional[Decimal] = Field(default=None, ge=0, decimal_places=2)

    # ✅ NEW: Agency can update features
    features: Optional[List[str]] = None

    # Agency website: gearbox, fuel, monthly and with-driver prices, and whether it's listed.
    transmission: Optional[Transmission] = None
    fuel_type: Optional[FuelType] = None
    monthly_rate: Optional[Decimal] = Field(default=None, gt=0, le=100_000_000, decimal_places=2)
    chauffeur_daily_rate: Optional[Decimal] = Field(default=None, gt=0, le=100_000_000, decimal_places=2)
    show_on_website: Optional[bool] = None

    @field_validator(*PRICE_FIELDS)
    @classmethod
    def whole_shillings(cls, v):
        return without_cents(v)

    @field_validator("body_type", "seats", "show_on_website", mode="before")
    @classmethod
    def no_clearing(cls, v):
        # Once set, body type and seats can be changed but not removed.
        if v is None:
            raise ValueError("Choose a value")
        return v

    @field_validator("plate_number")
    @classmethod
    def normalize_plate_number(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        return v.strip().upper()

    @field_validator("vin")
    @classmethod
    def normalize_vin(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        return v.strip().upper()

    @field_validator("insurance_company")
    @classmethod
    def blank_insurer_is_none(cls, v: Optional[str]) -> Optional[str]:
        return (v or "").strip() or None


class VehicleOut(VehicleBase):
    """
    Response schema for returning vehicle data to the frontend.
    """
    id: int
    tenant_id: int
    status: VehicleStatus
    mileage_due: bool = False

    insurance_doc: Optional[str] = None
    registration_doc: Optional[str] = None
    inspection_doc: Optional[str] = None
    service_doc: Optional[str] = None
    is_archived: bool
    archived_at: Optional[datetime] = None
    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)


class MileageUpdatePayload(BaseModel):
    current_mileage: int = Field(
        ge=0,
        description="New odometer reading (must be >= current mileage)",
    )
    next_service_km: Optional[int] = Field(
        default=None,
        ge=0,
        description="Optional next service interval",
    )
