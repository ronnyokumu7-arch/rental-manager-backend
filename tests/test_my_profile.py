"""My Profile: self-edit can't touch sign-in details; profile routes exist."""
import pytest
from pydantic import ValidationError

from app.schemas.auth import ChangeMyPasswordRequest, ConfirmMyEmailRequest
from app.schemas.user import MyProfileUpdate


@pytest.mark.parametrize(
    "field,value",
    [("email", "x@example.com"), ("password", "Hacked#2026"), ("role", "tenant_admin"),
     ("permissions", []), ("avatar_url", "http://evil"), ("id_number", "1"),
     ("job_title", "Accountant"), ("department", "Finance")],
)
def test_self_edit_refuses_sensitive_fields(field, value):
    with pytest.raises(ValidationError):
        MyProfileUpdate(**{field: value})


def test_self_edit_tidies_name_and_phone():
    out = MyProfileUpdate(full_name="  Jane   Doe ", phone_number="0712 345 678")
    assert out.full_name == "Jane Doe"
    assert out.phone_number == "+254712345678"
    with pytest.raises(ValidationError):
        MyProfileUpdate(phone_number="call me")


def test_password_change_needs_a_strong_new_password():
    with pytest.raises(ValidationError):
        ChangeMyPasswordRequest(current_password="x", new_password="weakpass")
    assert ChangeMyPasswordRequest(current_password="x", new_password="Strong#2026").new_password


def test_email_code_is_six_digits():
    assert ConfirmMyEmailRequest(challenge="c" * 30, code="123 456").code == "123456"
    with pytest.raises(ValidationError):
        ConfirmMyEmailRequest(challenge="c" * 30, code="12345")


def test_profile_routes_are_mounted():
    from app.main import app

    paths = app.openapi()["paths"]
    for path in (
        "/api/v1/auth/me/sign-ins",
        "/api/v1/auth/me/password",
        "/api/v1/auth/me/email",
        "/api/v1/auth/me/email/confirm",
        "/api/v1/partner/sign-ins",
    ):
        assert path in paths, path
