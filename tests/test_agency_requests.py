"""Demo requests from the landing site: form rules and quiet spam drops.

(The database side, including row security, is checked against a local
throwaway copy of the real structure; see app/routers/agency_requests.py.)
"""
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.core.limiter import limiter
from app.db.database import get_db
from app.routers import agency_requests
from app.routers.agency_requests import AgencyRequestIn

GOOD = {
    "agency_name": "  Alpha   Rentals ",
    "contact_name": "Ann Example",
    "email": "Ann@Example.COM ",
    "phone": "0712 345 678",
    "fleet_size": "6-15",
    "town": "Nairobi",
    "message": "We have 12 cars.\nMostly SUVs.",
    "elapsed_ms": 9000,
}


def test_form_values_are_tidied():
    form = AgencyRequestIn(**GOOD)
    assert form.agency_name == "Alpha Rentals"
    assert form.email == "ann@example.com"
    assert form.phone == "+254712345678"
    assert form.message == "We have 12 cars.\nMostly SUVs."


@pytest.mark.parametrize(
    "field,value",
    [("fleet_size", "100"), ("phone", "12"), ("email", "not-an-email"), ("agency_name", "A"), ("town", "")],
)
def test_bad_values_are_refused(field, value):
    with pytest.raises(ValidationError):
        AgencyRequestIn(**{**GOOD, field: value})


@pytest.fixture
def client():
    app = FastAPI()
    app.state.limiter = limiter
    app.include_router(agency_requests.router)

    class NoDb:
        def __getattr__(self, name):
            raise AssertionError("spam must be dropped before the database is touched")

    async def no_db():
        yield NoDb()

    app.dependency_overrides[get_db] = no_db
    was = limiter.enabled
    limiter.enabled = False  # the hourly limit is the limiter's job, not this test's
    yield TestClient(app)
    limiter.enabled = was


@pytest.mark.parametrize("extra", [{"website": "http://spam.example"}, {"elapsed_ms": 800}])
def test_spam_gets_the_normal_reply_and_is_not_stored(client, extra):
    res = client.post("/agency-requests", json={**GOOD, **extra})
    assert res.status_code == 202
    assert res.json()["received"] is True


def test_review_needs_a_super_admin(client):
    assert client.get("/agency-requests").status_code in (401, 403)
    assert client.get("/agency-requests/1").status_code in (401, 403)
    assert client.patch("/agency-requests/1", json={"status": "rejected"}).status_code in (401, 403)


@pytest.mark.asyncio
async def test_visitor_text_is_escaped_in_emails(monkeypatch):
    import app.services._email.agency_requests as mails

    sent = []

    async def fake_send(to, subject, html):
        sent.append(html)
        return True

    monkeypatch.setattr(mails, "_send", fake_send)
    evil = "<img src=x onerror=alert(1)>"
    await mails.send_agency_request_to_admins(
        ["a@example.com"], agency_name=evil, contact_name=evil, email="a@b.co",
        phone="+254712345678", fleet_size="6-15", town=evil, message="<script>x</script>",
    )
    await mails.send_agency_request_received("a@b.co", contact_name=evil, agency_name=evil)
    for html in sent:
        assert "<img src=x" not in html and "<script>x" not in html
        assert "&lt;img src=x" in html
