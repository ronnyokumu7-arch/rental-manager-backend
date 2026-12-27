"""Questions from the landing site's contact form: form rules, quiet spam drops,
and the email to the super-admins (nothing is stored)."""
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.core.limiter import limiter
from app.db.database import get_db
from app.routers import contact_messages
from app.routers.contact_messages import ContactMessageIn

GOOD = {
    "name": "  Ann   Example ",
    "email": "Ann@Example.COM ",
    "phone": "0712 345 678",
    "message": "How much does it cost?\nWe have 4 cars.",
    "elapsed_ms": 9000,
}


def test_form_values_are_tidied():
    form = ContactMessageIn(**GOOD)
    assert form.name == "Ann Example"
    assert form.email == "ann@example.com"
    assert form.phone == "+254712345678"
    assert form.message == "How much does it cost?\nWe have 4 cars."


def test_email_or_phone_alone_is_enough():
    assert ContactMessageIn(**{**GOOD, "phone": ""}).phone is None
    assert ContactMessageIn(**{**GOOD, "email": ""}).email is None


def test_a_way_to_reply_is_required():
    with pytest.raises(ValidationError):
        ContactMessageIn(**{**GOOD, "email": "", "phone": ""})


@pytest.mark.parametrize(
    "field,value",
    [("phone", "12"), ("email", "not-an-email"), ("name", "A"), ("message", "hi")],
)
def test_bad_values_are_refused(field, value):
    with pytest.raises(ValidationError):
        ContactMessageIn(**{**GOOD, field: value})


@pytest.fixture
def app_and_db(monkeypatch):
    app = FastAPI()
    app.state.limiter = limiter
    app.include_router(contact_messages.router)
    state = {"db_used": False, "emails": []}

    class FakeDb:
        async def execute(self, *a, **k):
            state["db_used"] = True

        async def scalars(self, *a, **k):
            state["db_used"] = True
            return ["boss@example.com"]

    async def fake_db():
        yield FakeDb()

    async def fake_send(to, **kwargs):
        state["emails"].append((to, kwargs))
        return True

    async def fake_rls(db):
        state["db_used"] = True

    monkeypatch.setattr(contact_messages, "send_contact_message_to_admins", fake_send)
    monkeypatch.setattr(contact_messages, "set_system_rls_context", fake_rls)
    app.dependency_overrides[get_db] = fake_db
    was = limiter.enabled
    limiter.enabled = False  # the hourly limit is the limiter's job, not this test's
    yield TestClient(app), state
    limiter.enabled = was


@pytest.mark.parametrize("extra", [{"website": "http://spam.example"}, {"elapsed_ms": 800}])
def test_spam_gets_the_normal_reply_and_sends_nothing(app_and_db, extra):
    client, state = app_and_db
    res = client.post("/contact-messages", json={**GOOD, **extra})
    assert res.status_code == 202
    assert res.json()["received"] is True
    assert state["emails"] == [] and state["db_used"] is False


def test_a_real_message_is_emailed_to_the_super_admins(app_and_db):
    client, state = app_and_db
    res = client.post("/contact-messages", json=GOOD)
    assert res.status_code == 202
    assert len(state["emails"]) == 1
    to, fields = state["emails"][0]
    assert to == ["boss@example.com"]
    assert fields["name"] == "Ann Example" and fields["phone"] == "+254712345678"


@pytest.mark.asyncio
async def test_visitor_text_is_escaped_in_the_email(monkeypatch):
    import app.services._email.contact_messages as mails

    sent = []

    async def fake_send(to, subject, html, reply_to=None):
        sent.append(html)
        return True

    monkeypatch.setattr(mails, "_send", fake_send)
    evil = "<img src=x onerror=alert(1)>"
    await mails.send_contact_message_to_admins(
        ["a@example.com"], name=evil, email="a@b.co", phone=None, message="<script>x</script>"
    )
    assert "<img src=x" not in sent[0] and "<script>x" not in sent[0]
    assert "&lt;img src=x" in sent[0]


@pytest.mark.asyncio
async def test_reply_goes_to_the_visitor_and_whatsapp_opens_their_number(monkeypatch):
    from app.services._email import contact_messages as mails

    sent = []

    async def fake_send(to, subject, html, reply_to=None):
        sent.append((html, reply_to))
        return True

    monkeypatch.setattr(mails, "_send", fake_send)

    await mails.send_contact_message_to_admins(
        ["admin@example.test"], name="Jane", email="jane@example.test", phone="+254712345678", message="Hello there"
    )
    html, reply_to = sent[-1]
    assert reply_to == "jane@example.test"
    assert "https://wa.me/254712345678" in html and "Chat on WhatsApp" in html
    assert "Press Reply" in html

    # No email: nothing to reply to. No phone: no WhatsApp button.
    await mails.send_contact_message_to_admins(
        ["admin@example.test"], name="Sam", email=None, phone="+254700000000", message="Call me please"
    )
    assert sent[-1][1] is None and "Press Reply" not in sent[-1][0]
    await mails.send_contact_message_to_admins(
        ["admin@example.test"], name="Ann", email="ann@example.test", phone=None, message="Email me please"
    )
    assert "wa.me" not in sent[-1][0]
