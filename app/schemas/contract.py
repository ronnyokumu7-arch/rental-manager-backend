# app/schemas/contract.py

import base64
from datetime import datetime
from collections.abc import Mapping
from typing import Any, Optional, List, Dict

from pydantic import BaseModel, computed_field, Field, field_validator

from app.models.contracts import ContractStatus


class ContractOut(BaseModel):
    id: int
    booking_id: int
    tenant_id: int
    contract_number: str
    status: ContractStatus
    pdf_path: Optional[str] = None
    signature_image_path: Optional[str] = None
    signed_at: Optional[datetime] = None
    share_token: Optional[str] = None
    share_token_expires_at: Optional[datetime] = None
    signed_by_client: bool = False
    client_signed_at: Optional[datetime] = None
    created_at: datetime
    updated_at: datetime

    # ✅ NEW: Handover Checklist & Second Signature
    handover_items: Optional[List[str]] = None
    handover_checklist: Optional[Dict[str, bool]] = None
    handover_signature_image_path: Optional[str] = None
    handover_signed_at: Optional[datetime] = None

    # ✅ FIXED: Was Optional["BookingOut"]. Typing it as BookingOut forced deep
    # nested validation, which read booking.vehicle (not eager-loaded) and
    # crashed with MissingGreenlet on async sessions. The field is exclude=True
    # and only feeds the computed fields below, so Any is correct and safe.
    booking: Optional[Any] = Field(default=None, exclude=True)

    @computed_field
    @property
    def booking_number(self) -> Optional[str]:
        """Extract booking number from linked booking."""
        if isinstance(self.booking, Mapping):
            return self.booking.get("booking_number")
        if self.booking and hasattr(self.booking, "booking_number"):
            return self.booking.booking_number
        return None

    @computed_field
    @property
    def client_id(self) -> Optional[int]:
        """Extract client ID from the linked booking's client."""
        if isinstance(self.booking, Mapping):
            client = self.booking.get("client")
            return client.get("id") if isinstance(client, Mapping) else None
        if self.booking and hasattr(self.booking, "client") and self.booking.client:
            return getattr(self.booking.client, "id", None)
        return None

    @computed_field
    @property
    def client_name(self) -> Optional[str]:
        """Extract client name from the linked booking's client."""
        if isinstance(self.booking, Mapping):
            client = self.booking.get("client")
            return client.get("full_name") if isinstance(client, Mapping) else None
        if self.booking and hasattr(self.booking, "client") and self.booking.client:
            return getattr(self.booking.client, "full_name", None)
        return None

    model_config = {"from_attributes": True}


class ContractPriceLine(BaseModel):
    label: str
    detail: Optional[str] = None
    amount: str


class ContractPrice(BaseModel):
    """The contract's price: the lines less the discount add up to the total.
    The deposit is separate (it goes back to the client)."""
    currency: str
    lines: List[ContractPriceLine]
    discount: str = "0"
    discount_reason: Optional[str] = None
    total: str
    deposit: str = "0"


class ContractHirer(BaseModel):
    """The company on a trip it pays for."""
    name: str
    person_role: str
    words: List[str]


class PublicContractView(BaseModel):
    """
    Schema for public contract viewing (no auth required).
    Only exposes data necessary for the client to review and sign.
    """
    contract_number: str
    booking_id: int
    booking_number: Optional[str] = None
    tenant_name: str
    
    # ✅ Owning tenant's branding (auto-resolved from the contract's tenant,
    # NOT from the logged-in session). Powers the public signing page header.
    tenant_logo_url: Optional[str] = None
    tenant_address: Optional[str] = None
    tenant_phone: Optional[str] = None
    tenant_email: Optional[str] = None
    
    client_name: str
    client_phone: Optional[str] = None
    id_number: Optional[str] = None
    vehicle_make: str
    vehicle_model: str
    vehicle_plate: str
    start_date: str
    end_date: str
    billable_days: Optional[int] = None
    version: int = 1
    # What the client is charged for the booking, and how it adds up.
    # Empty when a company pays (paid_by): the driver who signs sees no money.
    total_amount: Optional[str] = None
    price: Optional[ContractPrice] = None
    paid_by: Optional[str] = None
    # Who hires and what the signer answers for, in the contract's own words (company trips).
    hirer: Optional[ContractHirer] = None
    currency_code: str
    invoice_token: Optional[str] = None
    invoice_status: Optional[str] = None
    invoice_amount_due: Optional[str] = None
    invoice_amount_paid: Optional[str] = None
    status: ContractStatus
    signed_by_client: bool
    created_at: datetime
    
    # ✅ MILESTONE 2: Assigned driver (null for self-drive bookings)
    driver_name: Optional[str] = None
    driver_phone: Optional[str] = None
    driver_dl_number: Optional[str] = None

    # ✅ TERMS & POLICIES: Dynamic content for the public signing page
    contract_terms: Optional[str] = None
    contract_footer: Optional[str] = None
    effective_policies: Optional[List[Dict[str, Any]]] = None

    # ✅ NEW: Handover Checklist for the public signing page
    handover_items: Optional[List[str]] = None
    handover_checklist: Optional[Dict[str, bool]] = None
    handover_signed_at: Optional[datetime] = None


class ContractSignPayload(BaseModel):
    """
    Payload for client signature submission (Terms & Conditions).
    Signature must be a valid base64-encoded image (PNG/JPEG).
    """
    signature: str = Field(
        ...,
        description="Base64-encoded signature image (PNG or JPEG, max 2MB)"
    )

    @field_validator("signature")
    @classmethod
    def validate_signature(cls, v: str) -> str:
        """Validate that signature is valid base64 and within size limits."""
        if not v:
            raise ValueError("Signature cannot be empty")

        # Check if it's a data URL (e.g., "data:image/png;base64,...")
        if v.startswith("data:"):
            # Extract the base64 part after the comma
            parts = v.split(",", 1)
            if len(parts) != 2:
                raise ValueError("Invalid data URL format")
            v = parts[1]

        # Validate base64 encoding
        try:
            decoded = base64.b64decode(v, validate=True)
        except Exception:
            raise ValueError("Invalid base64 encoding")

        # Check size limit (2MB)
        max_size = 2 * 1024 * 1024  # 2MB
        if len(decoded) > max_size:
            raise ValueError("Signature image too large. Maximum size is 2MB")

        # Check magic bytes for PNG or JPEG
        if not (decoded.startswith(b"\x89PNG") or decoded.startswith(b"\xff\xd8\xff")):
            raise ValueError("Signature must be a PNG or JPEG image")

        return v


class ContractHandoverPayload(BaseModel):
    """
    Payload for client handover checklist submission.
    Includes the ticked checklist items and the second signature.
    """
    checklist: Dict[str, bool] = Field(
        ...,
        description="Dictionary of feature names to boolean check state"
    )
    signature: str = Field(
        ...,
        description="Base64-encoded signature image (PNG or JPEG, max 2MB)"
    )

    @field_validator("signature")
    @classmethod
    def validate_signature(cls, v: str) -> str:
        """Validate that signature is valid base64 and within size limits."""
        if not v:
            raise ValueError("Signature cannot be empty")

        if v.startswith("data:"):
            parts = v.split(",", 1)
            if len(parts) != 2:
                raise ValueError("Invalid data URL format")
            v = parts[1]

        try:
            decoded = base64.b64decode(v, validate=True)
        except Exception:
            raise ValueError("Invalid base64 encoding")

        max_size = 2 * 1024 * 1024  # 2MB
        if len(decoded) > max_size:
            raise ValueError("Signature image too large. Maximum size is 2MB")

        if not (decoded.startswith(b"\x89PNG") or decoded.startswith(b"\xff\xd8\xff")):
            raise ValueError("Signature must be a PNG or JPEG image")

        return v
