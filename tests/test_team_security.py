"""Signing a team member out everywhere, and reading their sign-in history."""
import os
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

os.environ.setdefault("SECRET_KEY", "test-secret-key-for-team-security-test-only")
os.environ.setdefault("ENCRYPTION_KEY", "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=")
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost:5432/team_security_test")

from app.core.errors import AuthorizationError
from app.models.users import User, UserRole
from app.partners.security import token_issued_before_password_change
from app.routers.user._helpers import _enforce_update_permission

NOW = datetime(2026, 12, 23, 9, 0, tzinfo=timezone.utc)


def test_no_stamps_means_every_sign_in_is_still_valid():
    assert User().sessions_valid_from is None


def test_the_later_of_password_change_and_sign_out_wins():
    user = User(password_changed_at=NOW - timedelta(days=3), sessions_ended_at=NOW)
    assert user.sessions_valid_from == NOW
    user = User(password_changed_at=NOW, sessions_ended_at=NOW - timedelta(days=3))
    assert user.sessions_valid_from == NOW
    assert User(sessions_ended_at=NOW).sessions_valid_from == NOW


def test_signing_out_everywhere_ends_tokens_issued_before_it():
    user = User(sessions_ended_at=NOW)
    before = int((NOW - timedelta(minutes=5)).timestamp())
    after = int((NOW + timedelta(minutes=5)).timestamp())
    assert token_issued_before_password_change(before, user.sessions_valid_from)
    assert not token_issued_before_password_change(after, user.sessions_valid_from)


def test_team_security_routes_are_mounted():
    from app.main import app

    paths = app.openapi()["paths"]
    assert "get" in paths["/api/v1/auth/sign-ins/users/{user_id}"]
    assert "post" in paths["/api/v1/auth/sessions/users/{user_id}/end-all"]


def _admin():
    return SimpleNamespace(id=7, role=UserRole.tenant_admin, tenant_id=1, email="owner@example.com")


@pytest.mark.asyncio
@pytest.mark.parametrize("change", [{"password": "NewPass#2026"}, {"email": "thief@example.com"}])
async def test_admin_cannot_change_own_email_or_password_without_my_profile(change):
    me = _admin()
    with pytest.raises(AuthorizationError, match="My Profile"):
        await _enforce_update_permission(me, me, change, db=None)


@pytest.mark.asyncio
async def test_admin_self_update_still_saves_name_phone_and_unchanged_email():
    me = _admin()
    await _enforce_update_permission(me, me, {"full_name": "Owner", "phone_number": "0712345678", "email": "Owner@Example.com "}, db=None)
