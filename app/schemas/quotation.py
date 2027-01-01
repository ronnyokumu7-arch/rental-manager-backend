from datetime import datetime
from decimal import Decimal
from typing import Any, Optional
from pydantic import BaseModel, EmailStr, Field, field_validator
from app.core.money import WholeMoney
from app.core.phone import require_phone
from app.models.quotations import QuotationStatus


class QuotationCreate(BaseModel):
    client_name: str = Field(..., min_length=2, max_length=255)
    client_email: Optional[EmailStr] = None
    client_phone: str = Field(..., max_length=50)
    vehicle_id: int
    pickup_at: datetime
    scheduled_return_at: datetime
    service_type: str = "selfdrive"
    pickup_location: Optional[str] = Field(default=None, max_length=255)
    return_location: Optional[str] = Field(default=None, max_length=255)
    destination: Optional[str] = Field(default=None, max_length=255)
    service_details: Optional[dict[str, Any]] = None
    toll_fees: WholeMoney = Field(default=Decimal("0"), ge=0, decimal_places=2)
    parking_fees: WholeMoney = Field(default=Decimal("0"), ge=0, decimal_places=2)
    delivery_fee: WholeMoney = Field(default=Decimal("0"), ge=0, decimal_places=2)
    discount_amount: WholeMoney = Field(default=Decimal("0"), ge=0, decimal_places=2)
    notes: Optional[str] = Field(default=None, max_length=2000)

    @field_validator("client_name", "client_phone")
    @classmethod
    def normalize_text(cls, value: str) -> str:
        return " ".join(value.split())

    @field_validator("client_phone")
    @classmethod
    def _check_phone(cls, v):
        return require_phone(v)


class QuotationOut(BaseModel):
    id: int
    tenant_id: int
    client_id: Optional[int] = None
    vehicle_id: int
    booking_id: Optional[int] = None
    client_status: Optional[str] = None
    client_verification_status: Optional[str] = None
    client_verification_token: Optional[str] = None
    invoice_token: Optional[str] = None
    invoice_status: Optional[str] = None
    invoice_amount_due: Optional[Decimal] = None
    invoice_amount_paid: Optional[Decimal] = None
    contract_token: Optional[str] = None
    contract_status: Optional[str] = None
    contract_signed: bool = False
    handover_signed: bool = False
    quotation_number: str
    status: QuotationStatus
    client_name: str
    client_email: Optional[str] = None
    client_phone: str
    service_type: str
    pickup_at: datetime
    scheduled_return_at: datetime
    pickup_location: Optional[str] = None
    return_location: Optional[str] = None
    destination: Optional[str] = None
    service_details: Optional[dict[str, Any]] = None
    daily_rate: Decimal
    amount_due: Decimal
    discount_amount: Decimal
    currency_code: str
    notes: Optional[str] = None
    share_token: str
    share_token_expires_at: datetime
    accepted_at: Optional[datetime] = None
    created_at: datetime
    updated_at: datetime
    model_config = {"from_attributes": True}


class QuotationBooked(BaseModel):
    """The booking staff made for an accepted quotation."""
    booking_id: int


class PublicQuotationOut(BaseModel):
    quotation_number: str
    status: QuotationStatus
    client_name: str
    tenant_name: str
    tenant_logo_url: Optional[str] = None
    tenant_phone: Optional[str] = None
    tenant_email: Optional[str] = None
    vehicle_name: str
    pickup_at: datetime
    scheduled_return_at: datetime
    pickup_location: Optional[str] = None
    return_location: Optional[str] = None
    destination: Optional[str] = None
    amount_due: Decimal
    discount_amount: Decimal
    daily_rate: Decimal
    currency_code: str
    notes: Optional[str] = None
    accepted_at: Optional[datetime] = None
    share_token_expires_at: datetime
    client_id: Optional[int] = None
    booking_id: Optional[int] = None
    client_status: Optional[str] = None
    client_verification_status: Optional[str] = None
    client_verification_token: Optional[str] = None
    invoice_token: Optional[str] = None
    invoice_status: Optional[str] = None
    invoice_amount_due: Optional[Decimal] = None
    invoice_amount_paid: Optional[Decimal] = None
    contract_token: Optional[str] = None
    contract_status: Optional[str] = None
    contract_signed: bool = False
    handover_signed: bool = False
