from datetime import datetime
from decimal import Decimal
from typing import Optional, List
from pydantic import BaseModel, Field, field_validator, ConfigDict
from app.models.vehicles import VehicleStatus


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
    
    # ✅ AGENCY PRICING: What the end-client pays per day.
    daily_rate: Decimal = Field(..., ge=0, decimal_places=2)
    
    current_mileage: int = Field(default=0, ge=0)
    next_service_km: Optional[int] = Field(default=None, ge=0)
    
    # ✅ Optional: Shouldn't block onboarding, required for activation later
    insurance_number: Optional[str] = Field(default=None, max_length=100)
    insurance_expiry: Optional[datetime] = None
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


class VehicleCreate(VehicleBase):
    pass


# ✅ NEW: Investor-specific Vehicle Creation Schema
class InvestorVehicleCreate(BaseModel):
    """
    ✅ Investors only provide physical car details. 
    No pricing fields. Pricing is handled later via the Lease Agreement / Agency Handoff.
    """
    make: str = Field(..., min_length=1, max_length=100)
    model: str = Field(..., min_length=1, max_length=100)
    year: int = Field(..., ge=1900, le=datetime.now().year + 1)
    plate_number: str = Field(..., min_length=1, max_length=50)
    vin: Optional[str] = Field(default=None, max_length=50)
    
    current_mileage: int = Field(default=0, ge=0)
    next_service_km: Optional[int] = Field(default=None, ge=0)
    expected_lease_rate: Optional[Decimal] = Field(default=None, ge=0, decimal_places=2)
    
    # ✅ Optional: Shouldn't block onboarding
    insurance_number: Optional[str] = Field(default=None, max_length=100)
    insurance_expiry: Optional[datetime] = None
    inspection_doc: Optional[str] = None
    
    notes: Optional[str] = None

    # ✅ NEW: Investors can list physical features of the car
    features: Optional[List[str]] = Field(default=None, description="List of available features/equipment")

    @field_validator("plate_number")
    @classmethod
    def normalize_plate_number(cls, v: str) -> str:
        return v.strip().upper()

    @field_validator("vin")
    @classmethod
    def normalize_vin(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        return v.strip().upper()


class VehicleUpdate(BaseModel):
    """
    ✅ Full update schema for AGENCY-OWNED vehicles.
    Agencies can update everything (except status/docs which are handled separately).
    """
    make: Optional[str] = Field(default=None, min_length=1, max_length=100)
    model: Optional[str] = Field(default=None, min_length=1, max_length=100)
    year: Optional[int] = Field(default=None, ge=1900, le=datetime.now().year + 1)
    plate_number: Optional[str] = Field(default=None, min_length=1, max_length=50)
    vin: Optional[str] = Field(default=None, max_length=50)
    daily_rate: Optional[Decimal] = Field(default=None, ge=0, decimal_places=2)
    current_mileage: Optional[int] = Field(default=None, ge=0)
    next_service_km: Optional[int] = Field(default=None, ge=0)
    insurance_number: Optional[str] = Field(default=None, max_length=100)
    insurance_expiry: Optional[datetime] = None
    inspection_doc: Optional[str] = None
    notes: Optional[str] = None

    supports_airport_transfer: Optional[bool] = None
    airport_transfer_base_rate: Optional[Decimal] = Field(default=None, ge=0, decimal_places=2)
    supports_wedding_service: Optional[bool] = None
    wedding_base_rate: Optional[Decimal] = Field(default=None, ge=0, decimal_places=2)

    # ✅ NEW: Agency can update features
    features: Optional[List[str]] = None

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


# ✅ NEW: Restricted update schema for INVESTOR-OWNED vehicles
class InvestorVehicleAgencyUpdate(BaseModel):
    """
    ✅ RESTRICTED: What agencies can update on an investor's car.
    Agencies can update operational/financial fields (daily_rate, mileage, services, lease rates).
    Agencies CANNOT update core identity/ownership fields (plate, VIN, insurance).
    """
    # ✅ ALLOWED: Financial & Operational
    daily_rate: Optional[Decimal] = Field(default=None, ge=0, decimal_places=2)
    current_mileage: Optional[int] = Field(default=None, ge=0)
    next_service_km: Optional[int] = Field(default=None, ge=0)
    notes: Optional[str] = None
    
    # ✅ ALLOWED: Service Toggles
    supports_airport_transfer: Optional[bool] = None
    airport_transfer_base_rate: Optional[Decimal] = Field(default=None, ge=0, decimal_places=2)
    supports_wedding_service: Optional[bool] = None
    wedding_base_rate: Optional[Decimal] = Field(default=None, ge=0, decimal_places=2)

    # ✅ ALLOWED: Investor Lease Agreement
    investor_lease_rate: Optional[Decimal] = Field(default=None, ge=0, decimal_places=2)
    lease_rate_type: Optional[str] = Field(default=None, max_length=20)  # 'daily' or 'monthly'
    lease_rate_locked: Optional[bool] = Field(default=None)

    # ✅ ALLOWED: Agency can update features on investor cars too
    features: Optional[List[str]] = None

    @field_validator("lease_rate_type")
    @classmethod
    def validate_lease_rate_type(cls, value: Optional[str]) -> Optional[str]:
        if value is not None and value not in {"daily", "monthly"}:
            raise ValueError("Lease rate type must be daily or monthly.")
        return value

    model_config = ConfigDict(extra="forbid")


class VehicleOut(VehicleBase):
    """
    Response schema for returning vehicle data to the frontend.
    """
    id: int
    tenant_id: int
    owner_id: Optional[int] = None  # ✅ CRITICAL: Identifies investor-owned vehicles
    status: VehicleStatus
    mileage_due: bool = False

    insurance_doc: Optional[str] = None
    registration_doc: Optional[str] = None
    inspection_doc: Optional[str] = None
    is_archived: bool
    archived_at: Optional[datetime] = None
    created_at: datetime
    updated_at: datetime

    # ✅ NEW: Investor Lease Agreement Fields (for frontend display)
    investor_lease_rate: Optional[Decimal] = None
    expected_lease_rate: Optional[Decimal] = None
    lease_rate_type: Optional[str] = None
    lease_rate_locked: bool = False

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
