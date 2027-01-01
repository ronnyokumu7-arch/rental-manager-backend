# app/schemas/client.py
from datetime import datetime, date
from typing import Optional, Literal
from pydantic import BaseModel, EmailStr, Field, field_validator, model_validator, computed_field
from app.models.clients import ClientStatus, IdType, ClientVerificationStatus
from app.core.phone import check_phone, require_phone
from app.core.standard_text import tax_pin

# ✅ DRIVING ARRANGEMENT: who drives the rental vehicle.
DrivingArrangement = Literal["pending", "self_drive", "own_driver", "chauffeur"]


class ClientDriverBlock(BaseModel):
    """
    ✅ PERSONAL DRIVER IDENTITY (own_driver arrangement only).
    """
    full_name: str = Field(..., min_length=2, max_length=150)
    phone: str = Field(..., max_length=30)
    id_number: str = Field(..., min_length=4, max_length=50)
    dl_number: str = Field(..., min_length=4, max_length=50)
    dl_expiry: Optional[date] = Field(default=None, description="Must be a future date")
    dl_issued_date: Optional[date] = Field(default=None, description="Must be a past date")

    id_image_front: Optional[str] = None
    dl_image_front: Optional[str] = None

    @field_validator("full_name")
    @classmethod
    def normalize_name(cls, v: str) -> str:
        return " ".join(v.split())

    @field_validator("phone")
    @classmethod
    def normalize_phone(cls, v: str) -> str:
        return require_phone(v)

    @field_validator("id_number", "dl_number")
    @classmethod
    def normalize_doc(cls, v: str) -> str:
        return v.strip().upper()

    @field_validator("dl_expiry")
    @classmethod
    def validate_dl_expiry(cls, v: Optional[date]) -> Optional[date]:
        if v is None:
            return None
        if v <= date.today():
            raise ValueError("Driver's license expiry must be a future date")
        return v

    @field_validator("dl_issued_date")
    @classmethod
    def validate_dl_issued(cls, v: Optional[date]) -> Optional[date]:
        if v is None:
            return None
        if v >= date.today():
            raise ValueError("Driver's license issue date must be in the past")
        return v


class ClientBase(BaseModel):
    first_name: str = Field(..., min_length=1, max_length=120)
    last_name: str = Field(..., min_length=1, max_length=120)

    email: Optional[EmailStr] = Field(default=None, max_length=255)
    phone: str = Field(..., max_length=50)

    id_type: IdType = Field(default=IdType.national_id, description="national_id | passport")
    id_number: str = Field(..., min_length=3, max_length=50)

    dl_number: Optional[str] = Field(default=None, max_length=50)
    dl_expiry: Optional[date] = Field(default=None, description="Must be a future date")
    dl_issued_date: Optional[date] = Field(default=None, description="Must be a past date")

    # Optional KRA PIN (or a foreign tax ID): printed on invoices and receipts.
    tax_pin: Optional[str] = Field(default=None, max_length=20)
    residential_address: Optional[str] = None
    work_address: Optional[str] = None
    next_of_kin_name: Optional[str] = Field(default=None, max_length=255)
    next_of_kin_phone: Optional[str] = Field(default=None, max_length=50)

    driving_arrangement: DrivingArrangement = "pending"
    driver: Optional[ClientDriverBlock] = None

    is_portal_user: bool = False
    password: Optional[str] = Field(default=None, min_length=8, max_length=128)

    @field_validator("first_name", "last_name")
    @classmethod
    def normalize_names(cls, v: str) -> str:
        return " ".join(v.split())

    @field_validator("phone")
    @classmethod
    def normalize_phone(cls, v: str) -> str:
        return require_phone(v)

    @field_validator("tax_pin", mode="before")
    @classmethod
    def clean_tax_pin(cls, v):
        return tax_pin(v) if isinstance(v, str) else v

    @field_validator("next_of_kin_phone")
    @classmethod
    def _check_kin_phone(cls, v: Optional[str]) -> Optional[str]:
        return check_phone(v)

    @field_validator("id_number")
    @classmethod
    def normalize_id_number(cls, v: str) -> str:
        return v.strip().upper()

    @field_validator("dl_number")
    @classmethod
    def normalize_dl_number(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        return v.strip().upper()

    @field_validator("dl_expiry")
    @classmethod
    def validate_dl_expiry(cls, v: Optional[date]) -> Optional[date]:
        if v is None:
            return None
        if v <= date.today():
            raise ValueError("Driver's license expiry must be a future date")
        return v

    @field_validator("dl_issued_date")
    @classmethod
    def validate_dl_issued_date(cls, v: Optional[date]) -> Optional[date]:
        if v is None:
            return None
        if v >= date.today():
            raise ValueError("Driver's license issue date must be in the past")
        return v

    @model_validator(mode="after")
    def validate_arrangement_consistency(self):
        if self.driving_arrangement == "self_drive":
            if not self.dl_number or not self.dl_expiry:
                raise ValueError("Licence number and expiry date are required for self-drive")
        elif self.driving_arrangement == "own_driver":
            if self.driver is None:
                raise ValueError("Driver details are required when 'own_driver' is selected")
            if not self.driver.dl_expiry:
                raise ValueError("Driver licence expiry date is required when 'own_driver' is selected")
            if (
                self.driver.dl_issued_date
                and self.driver.dl_issued_date >= self.driver.dl_expiry
            ):
                raise ValueError("Driver licence issue date must be before its expiry date")
        if self.driving_arrangement != "own_driver":
            self.driver = None
        if self.dl_issued_date and self.dl_expiry and self.dl_issued_date >= self.dl_expiry:
            raise ValueError("DL issue date must be before its expiry date")
        return self


class ClientCreate(ClientBase):
    pass


class ClientUpdate(BaseModel):
    first_name: Optional[str] = Field(default=None, min_length=1, max_length=120)
    last_name: Optional[str] = Field(default=None, min_length=1, max_length=120)
    full_name: Optional[str] = Field(default=None, min_length=1, max_length=255)
    email: Optional[EmailStr] = Field(default=None, max_length=255)
    phone: Optional[str] = Field(default=None, max_length=50)

    id_type: Optional[IdType] = None
    id_number: Optional[str] = Field(default=None, min_length=3, max_length=50)

    dl_number: Optional[str] = Field(default=None, max_length=50)
    dl_expiry: Optional[date] = Field(default=None, description="Must be a future date")
    dl_issued_date: Optional[date] = Field(default=None, description="Must be a past date")
    # Optional KRA PIN (or a foreign tax ID): printed on invoices and receipts.
    tax_pin: Optional[str] = Field(default=None, max_length=20)
    residential_address: Optional[str] = None
    work_address: Optional[str] = None
    next_of_kin_name: Optional[str] = Field(default=None, max_length=255)
    next_of_kin_phone: Optional[str] = Field(default=None, max_length=50)
    
    driving_arrangement: Optional[DrivingArrangement] = None
    driver: Optional[ClientDriverBlock] = None

    is_portal_user: Optional[bool] = None
    password: Optional[str] = Field(default=None, min_length=8, max_length=128)

    @field_validator("first_name", "last_name", "full_name")
    @classmethod
    def normalize_names(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        return " ".join(v.split())

    @field_validator("phone")
    @classmethod
    def normalize_phone(cls, v: Optional[str]) -> Optional[str]:
        return None if v is None else require_phone(v)

    @field_validator("tax_pin", mode="before")
    @classmethod
    def clean_tax_pin(cls, v):
        return tax_pin(v) if isinstance(v, str) else v

    @field_validator("next_of_kin_phone")
    @classmethod
    def _check_kin_phone(cls, v: Optional[str]) -> Optional[str]:
        return check_phone(v)

    @field_validator("id_number")
    @classmethod
    def normalize_id_number(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        return v.strip().upper()

    @field_validator("dl_number")
    @classmethod
    def normalize_dl_number(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        return v.strip().upper()

    @field_validator("dl_expiry")
    @classmethod
    def validate_dl_expiry(cls, v: Optional[date]) -> Optional[date]:
        if v is None:
            return None
        if v <= date.today():
            raise ValueError("Driver's license expiry must be a future date")
        return v

    @field_validator("dl_issued_date")
    @classmethod
    def validate_dl_issued_date(cls, v: Optional[date]) -> Optional[date]:
        if v is None:
            return None
        if v >= date.today():
            raise ValueError("Driver's license issue date must be in the past")
        return v


class ClientOut(BaseModel):
    id: int
    tenant_id: int
    
    # ✅ FIX: Made fields Optional to prevent 422 errors if DB has NULLs
    first_name: Optional[str] = None
    last_name: Optional[str] = None
    full_name: Optional[str] = None 
    email: Optional[EmailStr] = None
    phone: Optional[str] = None 

    id_type: Optional[IdType] = IdType.national_id
    id_number: Optional[str] = None

    dl_number: Optional[str] = None
    dl_expiry: Optional[date] = None
    dl_issued_date: Optional[date] = None
    
    # ✅ FIX: Made Optional to handle NULL in DB
    driving_arrangement: Optional[DrivingArrangement] = "pending"
    
    driver_full_name: Optional[str] = Field(default=None, exclude=True)
    driver_phone: Optional[str] = Field(default=None, exclude=True)
    driver_id_number: Optional[str] = Field(default=None, exclude=True)
    driver_dl_number: Optional[str] = Field(default=None, exclude=True)
    driver_dl_expiry: Optional[date] = Field(default=None, exclude=True)
    driver_dl_issued_date: Optional[date] = Field(default=None, exclude=True)
    driver_id_image_front: Optional[str] = Field(default=None, exclude=True)
    driver_dl_image_front: Optional[str] = Field(default=None, exclude=True)
    
    # ✅ FIX: Made Optional
    status: Optional[ClientStatus] = None 
    
    tax_pin: Optional[str] = None
    residential_address: Optional[str] = None
    work_address: Optional[str] = None
    next_of_kin_name: Optional[str] = None
    next_of_kin_phone: Optional[str] = None
    avatar_image: Optional[str] = None
    id_image_front: Optional[str] = None
    id_image_back: Optional[str] = None
    dl_image_front: Optional[str] = None

    verification_status: Optional[ClientVerificationStatus] = ClientVerificationStatus.unverified
    selfie_with_id_image: Optional[str] = None
    vetted_at: Optional[datetime] = None
    rejection_notes: Optional[str] = None

    is_flagged: bool = False
    flag_notes: Optional[str] = None

    is_portal_user: bool = False
    last_login_at: Optional[datetime] = None

    # Invited: made by "Invite client", not filled in yet (see models/clients.py)
    is_invited: bool = False
    invite_expires_at: Optional[datetime] = None

    is_archived: bool = False
    archived_at: Optional[datetime] = None
    
    # ✅ FIX: Made Optional
    created_at: Optional[datetime] = None 
    updated_at: Optional[datetime] = None 

    model_config = {"from_attributes": True}

    @computed_field  # type: ignore[prop-decorator]
    @property
    def driver(self) -> Optional[ClientDriverBlock]:
        if self.driving_arrangement != "own_driver":
            return None
        if not (self.driver_full_name and self.driver_phone
                and self.driver_id_number and self.driver_dl_number):
            return None
        # Stored data was checked when it was saved. Skip the input rules here:
        # a licence that has since expired must not crash every page that
        # shows this client (bookings, dashboard, clients).
        return ClientDriverBlock.model_construct(
            full_name=self.driver_full_name,
            phone=self.driver_phone,
            id_number=self.driver_id_number,
            dl_number=self.driver_dl_number,
            dl_expiry=self.driver_dl_expiry,
            dl_issued_date=self.driver_dl_issued_date,
            id_image_front=self.driver_id_image_front,
            dl_image_front=self.driver_dl_image_front,
        )
