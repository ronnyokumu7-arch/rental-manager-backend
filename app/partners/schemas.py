"""Request/response shapes for the partner portal.

Responses only ever carry what a partner may see about themself: no lockout
counters, token hashes, agency notes or anything about clients.
"""
from datetime import datetime
from typing import Optional

from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator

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

    model_config = ConfigDict(from_attributes=True)


class PartnerTokenOut(BaseModel):
    access_token: str
    refresh_token: str
    token_type: str = "bearer"
    partner: PartnerOut


class PartnerLoginRequest(_NormalizedEmail):
    # Login accepts any stored password; strength rules apply when setting one.
    password: str = Field(..., min_length=1, max_length=128)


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
