"""The client portal must not sign clients out by mistake:
- the profile photo has its own client link (the /files signing is staff-only, and
  the portal reads its 401 as "signed out");
- a password change keeps the pass's length (12 hours, or 30 days when remembered).
"""
from types import SimpleNamespace

import httpx
import pytest
from starlette.requests import Request

from app.core.security import decode_access_token
from app.routers import client_auth, files


def _client(tenant_id=7, avatar=None, client_id=5):
    return SimpleNamespace(id=client_id, tenant_id=tenant_id, avatar_image=avatar)


def _request_with(token: str | None) -> Request:
    headers = [(b"authorization", f"Bearer {token}".encode())] if token else []
    return Request({"type": "http", "method": "PATCH", "path": "/", "headers": headers, "client": ("1.1.1.1", 1)})


# ── Pass length ─────────────────────────────────────────────────────────────

def _hours(token):
    p = decode_access_token(token)
    return (p["exp"] - p["iat"]) / 3600, p


def test_client_pass_is_12_hours_or_30_days_when_remembered():
    hours, payload = _hours(client_auth.issue_client_token(_client()))
    assert hours == 12 and "rem" not in payload and payload["sub_type"] == "client"
    hours, payload = _hours(client_auth.issue_client_token(_client(), remembered=True))
    assert hours == 30 * 24 and payload["rem"] == 1


def test_staff_passes_are_unchanged():
    from app.core.config import get_settings
    from app.core.security import create_access_token

    hours, _ = _hours(create_access_token(subject="1"))
    assert hours * 60 == get_settings().access_token_expire_minutes


def test_password_change_keeps_the_pass_length():
    remembered = client_auth.issue_client_token(_client(), remembered=True)
    normal = client_auth.issue_client_token(_client())
    assert client_auth.pass_was_remembered(_request_with(remembered)) is True
    assert client_auth.pass_was_remembered(_request_with(normal)) is False
    assert client_auth.pass_was_remembered(_request_with(None)) is False
    assert client_auth.pass_was_remembered(_request_with("not-a-token")) is False


# ── Own photo link ──────────────────────────────────────────────────────────

class _Signer:
    def signed_url(self, path, ttl_seconds):
        return f"https://signed.example/{path}?ttl={ttl_seconds}"


@pytest.fixture
def signer(monkeypatch):
    monkeypatch.setattr(files, "get_backend", lambda: _Signer())


API = "https://api.example.com/api/v1/files/"


def test_own_photo_is_signed(signer):
    assert files.signed_link_for_own_file(f"{API}tenant_7/avatar/me.jpg", 7) == (
        "https://signed.example/tenant_7/avatar/me.jpg?ttl=600"
    )
    assert files.signed_link_for_own_file(f"{API}tenant_7/vetting/selfie.jpg?v=2", 7).startswith(
        "https://signed.example/tenant_7/vetting/selfie.jpg"
    )


@pytest.mark.parametrize(
    "stored",
    [
        None,
        "",
        "https://elsewhere.example/photo.jpg",  # not one of our stored files
        f"{API}tenant_8/avatar/me.jpg",  # another agency's file
        f"{API}tenant_7/secrets/me.jpg",  # unknown folder
        f"{API}tenant_7/avatar/../contract/x.pdf",  # path tricks
        f"{API}tenant_7/avatar/..",
        f"{API}tenant_7/avatar/",
    ],
)
def test_nothing_else_is_signed(signer, stored):
    assert files.signed_link_for_own_file(stored, 7) is None


async def _photo_status(client):
    import app.main as m
    from app.dependencies.auth import get_current_client

    m.app.dependency_overrides[get_current_client] = lambda: client
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=m.app), base_url="http://t") as h:
            return await h.get("/api/v1/clients/me/photo/signed")
    finally:
        m.app.dependency_overrides.pop(get_current_client, None)


@pytest.mark.asyncio
async def test_photo_endpoint_gives_the_link(signer):
    r = await _photo_status(_client(avatar=f"{API}tenant_7/avatar/me.jpg"))
    assert r.status_code == 200
    assert r.json()["url"].startswith("https://signed.example/tenant_7/avatar/me.jpg")
    assert "no-store" in r.headers["cache-control"]


@pytest.mark.asyncio
async def test_no_photo_is_404_never_401(signer):
    for avatar in (None, f"{API}tenant_8/avatar/me.jpg"):
        r = await _photo_status(_client(avatar=avatar))
        assert r.status_code == 404


@pytest.mark.asyncio
async def test_client_pass_still_cannot_use_staff_file_signing():
    import app.main as m

    token = client_auth.issue_client_token(_client())
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=m.app), base_url="http://t") as h:
        r = await h.get(
            "/api/v1/files/tenant_7/avatar/me.jpg/signed", headers={"Authorization": f"Bearer {token}"}
        )
    assert r.status_code == 401
