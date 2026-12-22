from datetime import datetime
from typing import List, Optional

from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator

from app.schemas.user import UserOut


class LoginRequest(BaseModel):
    """
    Login credentials.
    ✅ SECURITY: EmailStr strictly validates format (e.g., rejects "user@domain" without TLD)
    This prevents malformed emails from even reaching the database query.
    """
    email: EmailStr = Field(
        ...,
        description="User email address (must be valid format)"
    )
    
    password: str = Field(
        ...,
        min_length=8,
        max_length=128,
        description="User password (8-128 characters)"
    )

    # "Remember me": stay signed in on this device and skip the code, for as
    # long as it is used at least once every 7 days.
    # Unticked: the session ends 12 hours after signing in, whatever happens.
    remember: bool = False
    # From an earlier "Remember me" on this device; skips the emailed code.
    device_token: Optional[str] = Field(default=None, max_length=2048)

    @field_validator("email")
    @classmethod
    def normalize_email(cls, v: str) -> str:
        """Normalize email to lowercase to prevent case-sensitivity issues."""
        return v.lower().strip()


class TokenOut(BaseModel):
    """Authentication token response."""
    access_token: str
    refresh_token: str
    token_type: str = "bearer"
    user: UserOut
    # Only after "Remember me": this device skips the sign-in code while used at least weekly.
    device_token: Optional[str] = None


class DeviceOut(BaseModel):
    """A remembered device, as its owner (or their agency admin) sees it."""
    model_config = ConfigDict(from_attributes=True)

    id: int
    label: str
    created_at: datetime
    last_used_at: datetime
    last_ip: Optional[str] = None
    is_current: bool = False


class DeviceLimitOut(BaseModel):
    """The code was right, but this person already has the most remembered devices.
    Nothing was used up: send the same code again with replace_device_id, or
    with remember=false to sign in without remembering this device."""
    device_limit: bool = True
    max_devices: int
    devices: List[DeviceOut]


class LoginCodeChallengeOut(BaseModel):
    """The password was right; now the code emailed to the user is needed."""
    code_required: bool = True
    challenge: str
    sent_to: str
    expires_in_minutes: int


class VerifyLoginCodeRequest(BaseModel):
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


class SignInOut(BaseModel):
    """One line of someone's own sign-in history (My Profile)."""
    model_config = ConfigDict(from_attributes=True)

    id: int
    created_at: datetime
    outcome: str  # signed_in | wrong_password | wrong_code
    method: Optional[str] = None  # code | remembered
    label: str
    ip: Optional[str] = None


class ChangeMyPasswordRequest(BaseModel):
    """My Profile: change password while signed in; the current one must be proven."""
    model_config = ConfigDict(extra="forbid")

    current_password: str = Field(..., min_length=1, max_length=128)
    new_password: str = Field(..., min_length=8, max_length=128)

    @field_validator("new_password")
    @classmethod
    def _strong(cls, value: str) -> str:
        from app.partners.security import validate_password_strength

        return validate_password_strength(value)


class ChangeMyEmailRequest(BaseModel):
    """My Profile: step 1 of changing the sign-in email. A code goes to the new address."""
    model_config = ConfigDict(extra="forbid")

    new_email: EmailStr
    current_password: str = Field(..., min_length=1, max_length=128)

    @field_validator("new_email")
    @classmethod
    def _lower(cls, value: str) -> str:
        return value.strip().lower()


class ConfirmMyEmailRequest(BaseModel):
    """My Profile: step 2, the code from the new inbox."""
    model_config = ConfigDict(extra="forbid")

    challenge: str = Field(..., min_length=20, max_length=2048)
    code: str

    @field_validator("code")
    @classmethod
    def _six_digits(cls, value: str) -> str:
        digits = "".join(value.split())
        if len(digits) != 6 or not digits.isdigit():
            raise ValueError("Enter the 6-digit code from the email")
        return digits


class RefreshRequest(BaseModel):
    """
    Payload for /auth/refresh and /auth/logout endpoints.
    """
    refresh_token: str = Field(
        ..., 
        min_length=32,  # Opaque tokens generated by secrets.token_urlsafe(32) are 43 chars
        max_length=128,
        description="The opaque refresh token to rotate or revoke"
    )


class ForgotPasswordRequest(BaseModel):
    """
    Password reset initiation request.
    ✅ SECURITY: EmailStr ensures only valid email formats trigger the reset flow.
    The router will return a generic response regardless of whether the email exists
    to prevent user enumeration attacks.
    """
    email: EmailStr = Field(
        ...,
        description="Email address associated with the account"
    )

    @field_validator("email")
    @classmethod
    def normalize_email(cls, v: str) -> str:
        """Normalize email to lowercase."""
        return v.lower().strip()


class ResetPasswordRequest(BaseModel):
    """
    Password reset completion request.
    """
    token: str = Field(
        ...,
        min_length=32,
        max_length=256,
        description="The password reset token received via email"
    )
    
    new_password: str = Field(
        ...,
        min_length=8,
        max_length=128,
        description="New password (8-128 characters)"
    )

    @field_validator("new_password")
    @classmethod
    def validate_password_strength(cls, v: str) -> str:
        """
        ✅ SECURITY: Enforce basic password strength requirements.
        """
        if not any(c.isupper() for c in v):
            raise ValueError("Password must contain at least one uppercase letter")
        if not any(c.islower() for c in v):
            raise ValueError("Password must contain at least one lowercase letter")
        if not any(c.isdigit() for c in v):
            raise ValueError("Password must contain at least one digit")
        return v


class SessionOut(BaseModel):
    """
    Output schema for user session information.
    Used for "Where am I logged in?" UI and session management.
    """
    id: int
    user_id: int
    user_agent: Optional[str] = None
    ip_address: Optional[str] = None
    created_at: datetime
    expires_at: datetime
    revoked: bool
    revoked_at: Optional[datetime] = None
    is_current: bool = False  # ✅ Set by router when comparing with current token

    model_config = {"from_attributes": True}
