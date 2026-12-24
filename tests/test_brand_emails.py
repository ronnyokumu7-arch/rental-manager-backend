"""Royride (app.royride.com) emails and links carry Royride; everything else Rental Garage."""
import pytest
from fastapi import BackgroundTasks, FastAPI
from fastapi.testclient import TestClient

from app.core import brand as brand_mod
from app.core.brand import (
    PLATFORM,
    ROYRIDE,
    app_url,
    brand_for_origin,
    current_brand,
    reset_brand,
    use_brand_for_request,
)
from app.core.config import get_settings
from app.services._email import auth as auth_emails
from app.services._email import billing as billing_emails
from app.services._email import client as email_client
from app.services._email.templates import _premium_template


@pytest.fixture
def sent(monkeypatch):
    """Capture emails instead of sending them (subject, html, sender name)."""
    out = []

    async def fake_send(to, subject, html):
        out.append({"to": to, "subject": subject, "html": html, "from": email_client._from_name()})
        return True

    for mod in (auth_emails, billing_emails):
        monkeypatch.setattr(mod, "_send", fake_send)
    return out


@pytest.fixture
def royride():
    token = use_brand_for_request("https://app.royride.com")
    yield
    reset_brand(token)


def test_only_listed_addresses_get_a_brand():
    assert brand_for_origin("https://app.royride.com") is ROYRIDE
    assert brand_for_origin("HTTPS://APP.ROYRIDE.COM/") is ROYRIDE
    for other in (None, "", "https://app.rentalgarage.co.ke", "https://royride.com", "https://evil.example",
                  "https://app.royride.com.evil.example", "http://app.royride.com"):
        assert brand_for_origin(other) is PLATFORM, other


def test_links_follow_the_brand(royride):
    assert app_url("/login") == "https://app.royride.com/login"


def test_links_default_to_the_frontend_setting():
    assert current_brand() is PLATFORM
    assert app_url("/login") == get_settings().frontend_url.rstrip("/") + "/login"


def test_template_shows_royride_and_never_rental_garage(royride):
    html = _premium_template(title="Hi", body="<p>x</p>")
    assert "Royride Car Hire" in html
    assert "Rental" not in html and "Garage" not in html
    assert '<img src="https://app.royride.com/brand/royride-logo.png" alt="Royride Car Hire"' in html


RG_LOGO = '<img src="https://app.rentalgarage.co.ke/brand/rental-garage/wordmark-on-dark.png" alt="Rental Garage" height="30"'


def test_template_shows_the_rental_garage_logo():
    html = _premium_template(title="Hi", body="<p>x</p>")
    assert RG_LOGO in html
    assert "© " in html and "Rental Garage. All rights reserved." in html


@pytest.mark.asyncio
async def test_sign_in_code_email_is_royride(royride, sent):
    await auth_emails.send_login_code_email("a@example.com", "Ann", "123456", 10)
    (mail,) = sent
    assert mail["subject"] == "Your Royride Car Hire sign-in code: 123456"
    assert mail["from"] == "Royride Car Hire"
    assert "Garage" not in mail["html"]


@pytest.mark.asyncio
async def test_password_reset_email_is_royride(royride, sent):
    await auth_emails.send_password_reset_email("a@example.com", "Ann", app_url("/reset-password?token=t"))
    (mail,) = sent
    assert mail["subject"] == "Reset Your Royride Car Hire Password"
    assert "https://app.royride.com/reset-password?token=t" in mail["html"]
    assert "Garage" not in mail["html"]


@pytest.mark.asyncio
async def test_rental_garage_emails_unchanged(sent):
    await auth_emails.send_login_code_email("a@example.com", "Ann", "123456", 10)
    (mail,) = sent
    assert mail["subject"] == "Your Rental Garage sign-in code: 123456"
    assert mail["from"] == get_settings().from_name


@pytest.mark.asyncio
async def test_rental_garage_billing_never_white_labelled(royride, sent):
    """Rental Garage billing an agency stays Rental Garage, even from app.royride.com."""
    await billing_emails.send_subscription_past_due("owner@example.com", "Royride Car Hire", "1 Jan")
    (mail,) = sent
    assert RG_LOGO in mail["html"]
    assert mail["from"] == get_settings().from_name
    assert current_brand() is ROYRIDE  # back to the request's brand afterwards


def test_request_origin_sets_the_brand_for_the_request_and_its_background_work():
    from app.main import brand_from_origin

    seen = {}
    api = FastAPI()
    api.middleware("http")(brand_from_origin)

    def remember():
        seen["background"] = (current_brand().key, app_url("/x"))

    @api.post("/probe")
    async def probe(background_tasks: BackgroundTasks):
        background_tasks.add_task(remember)
        return {"brand": current_brand().key, "link": app_url("/x")}

    client = TestClient(api)
    r = client.post("/probe", headers={"Origin": "https://app.royride.com"})
    assert r.json() == {"brand": "royride", "link": "https://app.royride.com/x"}
    assert seen["background"] == ("royride", "https://app.royride.com/x")

    r = client.post("/probe", headers={"Origin": "https://app.rentalgarage.co.ke"})
    assert r.json()["brand"] == "rental-garage"
    assert seen["background"][0] == "rental-garage"

    r = client.post("/probe")
    assert r.json()["brand"] == "rental-garage"
    assert brand_mod.current_brand() is PLATFORM
