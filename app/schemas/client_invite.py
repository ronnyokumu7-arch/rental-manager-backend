# app/schemas/client_invite.py
from datetime import datetime
from typing import Optional

from pydantic import BaseModel, Field, field_validator

from app.models.client_invite import ClientInviteStatus
from app.models.clients import IdType
from app.core.phone import require_phone
from app.schemas.client import ClientBase


class ClientInviteCreate(BaseModel):
    """
    Tenant invites a client: first name, last name and phone are required,
    and the invite creates an "Invited" client row with them straight away.
    The person can correct them when they fill in the link. The same body
    gives an Invited row a new link (with any corrections).
    """
    ttl_days: int = Field(
        default=7, ge=1, le=30,
        description="How many days the link stays valid (1–30)",
    )
    first_name: str = Field(..., min_length=1, max_length=120)
    last_name: str = Field(..., min_length=1, max_length=120)
    phone: str = Field(..., max_length=50)

    @field_validator("first_name", "last_name")
    @classmethod
    def _normalize_names(cls, v: str) -> str:
        v = " ".join(v.split())
        if not v:
            raise ValueError("Enter a name.")
        return v

    @field_validator("phone")
    @classmethod
    def _check_phone(cls, v: str) -> str:
        return require_phone(v)


class ClientInviteOut(BaseModel):
    """
    Invite ledger row for the tenant UI.
    `is_expired` / `is_live` are read-time properties on the model —
    Pydantic picks them up via from_attributes, no cleanup job needed.

    ✅ MILESTONE: `uploaded_files` exposes per-slot upload progress
    (keys: avatar | id_front | dl_front) so the tenant can see
    how far the invitee got before submitting. URLs are tenant-owned
    (authenticated storage), safe to expose here.
    """
    id: int
    tenant_id: int
    token: str                      # frontend builds {origin}/invite/{token}
    status: ClientInviteStatus
    expires_at: datetime
    expected_name: Optional[str] = None     # ✅ who we're expecting
    expected_phone: Optional[str] = None    # ✅ who we're expecting
    accepted_client_id: Optional[int] = None
    client_id: Optional[int] = None          # the Invited client row
    created_at: datetime
    is_expired: bool = False
    is_live: bool = False

    # ✅ MILESTONE: per-slot upload progress for the invite ledger
    uploaded_files: Optional[dict] = None

    model_config = {"from_attributes": True}


class PublicInvitePreviewOut(BaseModel):
    """
    ✅ WHAT THE PUBLIC PAGE SEES for a VALID invite:
    agency branding + expiry notice. Nothing sensitive.
    (expected_* and uploaded_files are intentionally NOT exposed here — privacy.)
    Invalid/expired/revoked invites → endpoint returns 410 Gone instead.
    """
    tenant_name: str
    tenant_logo_url: Optional[str] = None
    tenant_phone: Optional[str] = None
    tenant_email: Optional[str] = None
    expires_at: datetime
    # What the agency typed when inviting, to start the form with. Only the
    # person holding the link sees it, and they can change it.
    first_name: Optional[str] = None
    last_name: Optional[str] = None
    phone: Optional[str] = None


class ClientIntakeCreate(ClientBase):
    """
    ✅ PUBLIC ONBOARDING SUBMISSION.
    Inherits the upgraded ClientBase: name split, required ID slot,
    driving arrangement + optional driver block, all normalizers.

    Documents and driving details intentionally do not gate intake. They are
    captured through the single-use verification link after the account is
    created, where conditional requirements can be enforced consistently.

    Security: status / is_flagged / vetting fields are NOT in this schema —
    the server hardcodes status=pending, verification_status=unverified and
    computes risk flags itself.
    """
    id_type: IdType = Field(
        ..., description="Choose exactly one: national_id | passport"
    )
    id_number: str = Field(..., min_length=3, max_length=50)

    # Legacy clients may still submit documents with intake. New clients do
    # not need to provide any of these fields.
    avatar_image: Optional[str] = Field(default=None, max_length=500)
    id_image_front: Optional[str] = Field(default=None, max_length=500)
    dl_image_front: Optional[str] = Field(default=None, max_length=500)
