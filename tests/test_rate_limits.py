"""Who a rate limit counts: the person on signed-in routes, the address on
public ones. Runs the real app with counts kept in memory."""
import pytest
from fastapi.testclient import TestClient
from limits.storage import MemoryStorage
from limits.strategies import FixedWindowRateLimiter

from app.core.limiter import limiter
from app.core.security import create_access_token


@pytest.fixture
def api(monkeypatch):
    from app.db.database import get_db
    from app.main import app

    storage = MemoryStorage()
    monkeypatch.setattr(limiter, "_storage", storage)
    monkeypatch.setattr(limiter, "_limiter", FixedWindowRateLimiter(storage))
    monkeypatch.setattr(limiter, "_storage_dead", False)
    monkeypatch.setattr(limiter, "enabled", True)

    keys = []
    hit = limiter._limiter.hit
    monkeypatch.setattr(limiter._limiter, "hit", lambda item, *ids, **k: keys.append(ids[0]) or hit(item, *ids, **k))

    async def signed_in():
        from types import SimpleNamespace
        return SimpleNamespace(id=1, tenant_id=1, role=None)

    async def no_db():
        yield None

    from app.dependencies.auth import get_current_user
    monkeypatch.setitem(app.dependency_overrides, get_current_user, signed_in)
    monkeypatch.setitem(app.dependency_overrides, get_db, no_db)
    client = TestClient(app, raise_server_exceptions=False)
    client.keys = keys
    return client


def _as(person: int, kind: str | None = None) -> dict:
    token = create_access_token(str(person), {"sub_type": kind} if kind else None)
    return {"Authorization": f"Bearer {token}"}


DEFAULTS = "/api/v1/policies/defaults"  # signed in, 60 a minute


def test_one_busy_colleague_does_not_block_another(api):
    codes = [api.get(DEFAULTS, headers=_as(7)).status_code for _ in range(61)]
    assert codes[59] != 429 and codes[60] == 429
    assert api.get(DEFAULTS, headers=_as(8)).status_code != 429


def test_the_message_says_what_happened(api):
    for _ in range(61):
        reply = api.get(DEFAULTS, headers=_as(7))
    assert reply.status_code == 429
    assert "too quickly" in reply.json()["message"]


def test_a_made_up_token_counts_per_address(api):
    for i in range(3):
        api.get(DEFAULTS, headers={"Authorization": f"Bearer made-up-{i}"})
    assert set(api.keys) == {"testclient"}


def test_staff_client_and_partner_numbers_are_kept_apart(api):
    for kind in (None, "client", "partner"):
        api.get("/api/v1/live/staff", headers=_as(7, kind))
    assert api.keys == ["staff:7", "client:7", "partner:7"]


PASSWORD = {"email": "someone@example.com", "password": "Wrong#2026x"}
CODE = {"challenge": "x" * 40, "code": "123456"}


@pytest.mark.parametrize("path, body, allowed", [
    ("/api/v1/auth/login", PASSWORD, 15), ("/api/v1/auth/verify-code", CODE, 15),
    ("/api/v1/partner/auth/login", PASSWORD, 5), ("/api/v1/clients/login/start", PASSWORD, 10),
])
def test_sign_in_counts_per_address_even_with_a_token(api, path, body, allowed, monkeypatch):
    from app.core.config import get_settings
    monkeypatch.setattr(get_settings(), "login_rate_limit", 5)
    monkeypatch.setattr(get_settings(), "staff_login_rate_limit", 15)
    codes = [api.post(path, json=body, headers=_as(i)).status_code for i in range(allowed + 1)]
    assert 422 not in codes
    assert 429 not in codes[:allowed] and codes[allowed] == 429
    assert set(api.keys) == {"testclient"}
