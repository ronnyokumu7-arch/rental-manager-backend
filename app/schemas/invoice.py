# app/schemas/invoice.py
from datetime import datetime, date
from decimal import Decimal
from typing import Any, Optional

from pydantic import BaseModel, computed_field, Field, field_validator

from app.core.money import WholeMoney
from app.models.invoices import InvoiceStatus
from app.models.payments import PaymentMethod


class InvoiceCreate(BaseModel):
    booking_id: int
    due_date: datetime
    notes: Optional[str] = Field(default=None, max_length=500)
    amount_due: Optional[WholeMoney] = Field(default=None, ge=0, decimal_places=2)
    currency_code: Optional[str] = Field(default="KES", min_length=3, max_length=3)
    discount_amount: Optional[WholeMoney] = Field(default=Decimal("0"), ge=0, decimal_places=2)
    discount_percent: Optional[Decimal] = Field(default=Decimal("0"), ge=0, le=100, decimal_places=6)
    discount_reason: Optional[str] = Field(default=None, max_length=500)

    @field_validator("currency_code")
    @classmethod
    def validate_currency_code(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        return v.upper()


class InvoiceUpdate(BaseModel):
    notes: Optional[str] = Field(default=None, max_length=500)
    amount_due: Optional[WholeMoney] = Field(default=None, ge=0, decimal_places=2)
    due_date: Optional[datetime] = None
    currency_code: Optional[str] = Field(default=None, min_length=3, max_length=3)
    discount_amount: Optional[WholeMoney] = Field(default=None, ge=0, decimal_places=2)
    discount_percent: Optional[Decimal] = Field(default=None, ge=0, le=100, decimal_places=6)
    discount_reason: Optional[str] = Field(default=None, max_length=500)

    @field_validator("currency_code")
    @classmethod
    def validate_currency_code(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        return v.upper()


class InvoiceOut(BaseModel):
    id: int
    tenant_id: int
    booking_id: Optional[int] = None
    invoice_number: str
    status: InvoiceStatus

    # ✅ LIFECYCLE: quotation | invoice (morphs to invoice on client accept).
    # Legacy rows default to "invoice".
    doc_type: str = "invoice"
    invoice_kind: str = "booking"

    amount_due: Decimal
    amount_paid: Decimal
    currency_code: str
    due_date: datetime
    paid_at: Optional[datetime] = None
    pdf_path: Optional[str] = None
    notes: Optional[str] = None
    share_token: Optional[str] = None
    share_token_expires_at: Optional[datetime] = None
    created_at: datetime
    updated_at: datetime
    discount_amount: Decimal
    discount_percent: Decimal
    discount_reason: Optional[str] = None

    # ✅ FIXED: Was Optional["BookingOut"]. Typing it as BookingOut forced deep
    # nested validation, which read booking.vehicle (not eager-loaded) and
    # crashed with MissingGreenlet on async sessions. The field is exclude=True
    # and only feeds the computed fields below, so Any is correct and safe.
    booking: Optional[Any] = Field(default=None, exclude=True)

    # ✅ CHANGED: Converted from @computed_field to regular mutable fields
    # (so we can set them manually in serialize_invoice)
    booking_number: Optional[str] = None
    client_id: Optional[int] = None
    client_name: Optional[str] = None
    client_phone: Optional[str] = None
    company_id: Optional[int] = None  # the company that pays: the client_ fields are its own
    traveller_name: Optional[str] = None  # a company's trip: who drives or travels
    vehicle_plate: Optional[str] = None
    vehicle_name: Optional[str] = None

    @computed_field
    @property
    def remaining_balance(self) -> Decimal:
        return max(Decimal("0"), self.amount_due - (self.amount_paid or Decimal("0")))

    model_config = {"from_attributes": True}


class PublicPaymentDetails(BaseModel):
    """
    Nested object carrying ONLY the payment methods the tenant has configured
    in their dedicated gateway tables (MpesaConfig, BankAccountConfig, etc.).
    Never fabricates missing fields — strict policy.
    """
    # ── M-Pesa (from MpesaConfig) ───────────────────────────────────
    method_type: Optional[str] = None        # "paybill" | "till" | "pochi"
    business_shortcode: Optional[str] = None # Paybill number
    till_number: Optional[str] = None        # Till or Pochi number
    account_number: Optional[str] = None     # Paybill account reference
    account_name: Optional[str] = None       # Display name for clients

    # ── Airtel Money (from AirtelMoneyConfig) ───────────────────────
    airtel_number: Optional[str] = None

    # ── Bank Transfer (from BankAccountConfig) ──────────────────────
    bank_name: Optional[str] = None
    bank_account_number: Optional[str] = None
    bank_account_name: Optional[str] = None
    branch_code: Optional[str] = None
    swift_code: Optional[str] = None
    currency: Optional[str] = None

    # ── Fallback (from TenantProfile) ───────────────────────────────
    tenant_phone: Optional[str] = None       # Used for "Send Money" fallback


class PublicPaymentCreate(BaseModel):
    """Client self-reported payment on the public portal."""
    amount: Decimal = Field(..., gt=0, decimal_places=2)
    method: PaymentMethod = Field(..., description="mpesa | manual | bank | airtel_money")
    reference: Optional[str] = Field(default=None, max_length=100)
    notes: Optional[str] = Field(default=None, max_length=500)

    @field_validator("reference")
    @classmethod
    def require_reference_for_mobile_money(cls, v, info):
        method = info.data.get("method")
        if method in (PaymentMethod.mpesa, PaymentMethod.airtel_money) and not (v and v.strip()):
            raise ValueError("Transaction reference is required for M-Pesa and Airtel Money payments")
        return v


class PublicDepositLine(BaseModel):
    """The booking's security deposit, shown next to the rent on the payment page.
    Paid through its own link (token); held for the client, given back at return
    less any extra charges."""
    amount_due: Decimal
    amount_paid: Decimal = Decimal("0")
    remaining_balance: Decimal = Decimal("0")
    payment_reported: bool = False
    token: Optional[str] = None


class PublicPriceLine(BaseModel):
    """One line of the price before any discount, as on the PDF."""
    label: str
    detail: Optional[str] = None
    amount: Decimal


class PublicPaidBack(BaseModel):
    """Money that went back to the client from this invoice (app/services/invoice_refunds.py)."""
    amount: Decimal
    paid_at: datetime
    method: Optional[str] = None
    reference: Optional[str] = None
    reason: Optional[str] = None


class PublicInvoiceView(BaseModel):
    """
    ✅ CLEAN CONTRACT: Declares EVERY field the public router returns.

    ✅ LIFECYCLE: `doc_type` drives the morphing public page:
      - "quotation" → [Accept & Confirm] [Cancel Booking] [Reschedule]
      - "invoice"   → [Confirm Booking] when pending, plus [Pay] / [Record Payment]
    """
    id: int
    invoice_number: str
    status: InvoiceStatus
    doc_type: str = "invoice"
    invoice_kind: str = "booking"
    amount_due: Decimal
    amount_paid: Decimal
    remaining_balance: Decimal
    
    # ✅ NEW: The exact amount of the pending payment awaiting confirmation
    pending_amount: Decimal = Field(default=Decimal("0"), ge=0, decimal_places=2)
    
    payment_reported: bool
    currency_code: str
    due_date: datetime
    paid_at: Optional[datetime] = None
    created_at: datetime
    discount_amount: Decimal
    discount_percent: Decimal
    discount_reason: Optional[str] = None
    # The original price at the daily rate on file, fees, and any price adjustment.
    price_lines: list[PublicPriceLine] = Field(default_factory=list)
    notes: Optional[str] = None
    client_name: Optional[str] = None
    client_phone: Optional[str] = None
    # A trip a company pays for (client_name is the company).
    is_company: bool = False
    order_label: Optional[str] = None
    traveller_name: Optional[str] = None
    tenant_name: Optional[str] = None

    # Vehicle (split for clean rendering)
    vehicle_description: Optional[str] = None
    vehicle_name: Optional[str] = None
    vehicle_plate: Optional[str] = None

    # ✅ MILESTONE 2: Assigned driver (null for self-drive bookings)
    driver_name: Optional[str] = None
    driver_phone: Optional[str] = None
    driver_dl_number: Optional[str] = None

    # Booking reference
    booking_number: Optional[str] = None
    booking_status: Optional[str] = None
    # Only a self-drive can be rescheduled from the link; other services ask the agency.
    service_type: Optional[str] = None
    booking_start_date: Optional[str] = None
    booking_end_date: Optional[str] = None
    contract_token: Optional[str] = None
    contract_signed: Optional[bool] = None

    # ✅ Header Identity (from TenantProfile)
    tenant_logo_url: Optional[str] = None
    tenant_email: Optional[str] = None
    tenant_phone: Optional[str] = None

    # ✅ Dynamic Payment Channels (from Gateway Config Tables)
    payment_details: Optional[PublicPaymentDetails] = None
    # Rent invoice only: the booking's deposit, if it has one.
    deposit: Optional[PublicDepositLine] = None
    # Money paid back to the client from this invoice, oldest first. amount_paid is
    # already net of it, so a discount paid back in full reads as paid, nothing left.
    paid_back: list[PublicPaidBack] = Field(default_factory=list)
