"""Request/response shapes for the partner portal.

Responses only ever carry what a partner may see about themself: no lockout
counters, token hashes, agency notes or anything about clients.
"""
from datetime import datetime
from typing import Optional

from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator

from app.core.phone import normalize_phone
from app.partners.security import validate_password_strength


class _NormalizedEmail(BaseModel):
    email: EmailStr

    @field_validator("email")
    @classmethod
    def _normalize_email(cls, value: str) -> str:
        return value.strip().lower()


class PartnerOut(BaseModel):
    id: int
    tenant_id: int
    full_name: str
    email: str
    phone_number: Optional[str] = None
    avatar_url: Optional[str] = None
    email_verified: bool
    last_login_at: Optional[datetime] = None
    password_changed_at: Optional[datetime] = None
    created_at: Optional[datetime] = None

    model_config = ConfigDict(from_attributes=True)


class PartnerContactIn(BaseModel):
    """What a partner may change about themself. Payout details are NOT here:
    only the agency changes those, so a stolen session can't redirect money."""

    model_config = ConfigDict(extra="forbid")

    phone_number: Optional[str] = Field(default=None, max_length=30)

    @field_validator("phone_number")
    @classmethod
    def _phone(cls, value: Optional[str]) -> Optional[str]:
        value = " ".join((value or "").split())
        if not value:
            return None
        digits = sum(ch.isdigit() for ch in value)
        allowed = set("0123456789+ ()-")
        if any(ch not in allowed for ch in value) or "+" in value[1:] or not 9 <= digits <= 15:
            raise ValueError("Enter a phone number like +254 712 345 678 or 0712 345 678.")
        # The standard stored form, so "0712 345 678" and "+254712345678" are the same number.
        return normalize_phone(value)


class PartnerEmailChangeRequest(_NormalizedEmail):
    """Ask to move sign-in to a new email. The current password must be proven;
    nothing changes until the link sent to the new address is opened."""

    model_config = ConfigDict(extra="forbid")

    current_password: str = Field(..., min_length=1, max_length=128)


class PartnerEmailConfirmIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    token: str = Field(..., min_length=20, max_length=2048)


class PartnerTokenOut(BaseModel):
    access_token: str
    refresh_token: str
    token_type: str = "bearer"
    partner: PartnerOut
    # Only after "Remember me": this device skips the sign-in code while used at least weekly.
    device_token: Optional[str] = None


class PartnerLoginRequest(_NormalizedEmail):
    # Login accepts any stored password; strength rules apply when setting one.
    password: str = Field(..., min_length=1, max_length=128)
    # From an earlier "Remember me" on this device; skips the emailed code.
    device_token: Optional[str] = Field(default=None, max_length=2048)


class PartnerCodeChallengeOut(BaseModel):
    """The password was right; now the code emailed to the partner is needed."""

    code_required: bool = True
    challenge: str
    sent_to: str
    expires_in_minutes: int


class PartnerVerifyCodeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    challenge: str = Field(..., min_length=20, max_length=2048)
    code: str
    remember: bool = False
    # At the device limit: forget this remembered device to make room for this one.
    replace_device_id: Optional[int] = Field(default=None, ge=1)

    @field_validator("code")
    @classmethod
    def _six_digits(cls, value: str) -> str:
        digits = "".join(value.split())
        if len(digits) != 6 or not digits.isdigit():
            raise ValueError("Enter the 6-digit code from the email")
        return digits


class PartnerRefreshRequest(BaseModel):
    refresh_token: Optional[str] = Field(default=None, min_length=32, max_length=128)


class PartnerSetupRequest(_NormalizedEmail):
    """Accept an invite: prove the email + invite token, choose a password."""

    token: str = Field(..., min_length=32, max_length=128)
    password: str = Field(..., min_length=8, max_length=128)

    @field_validator("password")
    @classmethod
    def _strong_password(cls, value: str) -> str:
        return validate_password_strength(value)


class PartnerForgotPasswordRequest(_NormalizedEmail):
    pass


class PartnerResetPasswordRequest(_NormalizedEmail):
    token: str = Field(..., min_length=32, max_length=128)
    new_password: str = Field(..., min_length=8, max_length=128)

    @field_validator("new_password")
    @classmethod
    def _strong_password(cls, value: str) -> str:
        return validate_password_strength(value)


class PartnerChangePasswordRequest(BaseModel):
    """Change password while signed in: the current password must be proven."""

    current_password: str = Field(..., min_length=1, max_length=128)
    new_password: str = Field(..., min_length=8, max_length=128)

    @field_validator("new_password")
    @classmethod
    def _strong_password(cls, value: str) -> str:
        return validate_password_strength(value)
