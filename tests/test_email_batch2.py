"""Contract, billing and commission emails (2026-12-25 rewrite), and the trial reminder schedule."""
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace

import pytest

from app.jobs import subscription_jobs
from app.models.subscriptions import SubscriptionStatus
from app.services._email import billing, commission, contracts
from app.services._email.agency import email_when
from app.services._email.templates import Agency


@pytest.fixture
def sent(monkeypatch):
    out = []

    async def fake_send(to, subject, html):
        out.append({"to": to, "subject": subject, "html": html})
        return True

    for mod in (billing, commission, contracts):
        monkeypatch.setattr(mod, "_send", fake_send)
    return out


def test_email_dates_are_kenyan_time_and_readable():
    utc = datetime(2026, 12, 26, 7, 0, tzinfo=timezone.utc)
    assert email_when(utc) == "26 Dec 2026, 10:00"
    assert email_when(utc, with_time=False) == "26 Dec 2026"
    assert email_when(date(2027, 1, 5)) == "5 Jan 2027"
    assert email_when(None) == ""


@pytest.mark.asyncio
async def test_contract_email_is_from_the_agency(sent):
    agency = Agency("Test Agency", phone="+254712345678")
    await contracts.send_contract_to_client(
        "jane@example.com", "Jane Wanjiru", "TA-0042", "Toyota Prado (KDA 123A)",
        "26 Dec 2026, 10:00", "30 Dec 2026, 10:00", "45000", "KES", "https://x/sign",
        agency=agency, link_expires="24 Jan 2027",
    )
    (mail,) = sent
    assert mail["subject"] == "Your rental contract TA-0042 is ready to sign"
    assert "Test Agency has prepared your rental contract" in mail["html"]
    assert "until <strong>24 Jan 2027</strong>" in mail["html"]
    assert "The Test Agency team" in mail["html"]


@pytest.mark.asyncio
async def test_billing_buttons_open_the_billing_settings(sent):
    await billing.send_subscription_past_due("o@a.co", "Test Agency", "02 Jan 2027")
    await billing.send_subscription_suspended("o@a.co", "Test Agency")
    for mail in sent:
        assert "/dashboard/settings?module=billing" in mail["html"]
        assert "/invoices" not in mail["html"]
    # Overdue keeps full access during the grace period: the email must not say otherwise.
    assert "Everything keeps working as normal until" in sent[0]["html"]


@pytest.mark.asyncio
async def test_trial_warning_says_what_comes_next(sent):
    await billing.send_trial_ending_warning("o@a.co", "Test Agency", 3, "28 Dec 2026")
    await billing.send_trial_ending_warning("o@a.co", "Test Agency", 1, "28 Dec 2026", starter=True)
    assert sent[0]["subject"] == "Your free trial ends in 3 days"
    assert "14-day starter trial" in sent[0]["html"]
    assert sent[1]["subject"] == "Your starter trial ends tomorrow"
    assert "view-only" in sent[1]["html"]


@pytest.mark.asyncio
@pytest.mark.parametrize("days, subject_start", [
    (5, "Your commission statement: KES 4,500.00 for 3 trips"),
    (1, "Reminder: KES 4,500.00 commission due tomorrow"),
    (0, "Action needed: KES 4,500.00 commission is overdue"),
])
async def test_commission_statement_gets_firmer(sent, days, subject_start):
    await commission.send_commission_statement(
        "o@a.co", "Test Agency", 3, Decimal("4500"), days, paybill="123456", account_number="TA",
    )
    (mail,) = sent
    assert mail["subject"] == subject_start
    assert "M-Pesa PayBill 123456" in mail["html"]
    assert "/commission/pay" in mail["html"]


class _Result:
    def __init__(self, subs):
        self._subs = subs

    def scalars(self):
        return self

    def all(self):
        return self._subs


class _Db:
    def __init__(self, subs):
        self.subs = subs

    async def execute(self, stmt):
        return _Result(self.subs)


@pytest.mark.asyncio
@pytest.mark.parametrize("end_hour, end_minute", [(14, 0), (12, 0), (0, 5), (23, 55)])
async def test_trial_reminders_go_out_on_7_3_and_1_days_only(monkeypatch, end_hour, end_minute):
    """Night after night, a trial ending at any hour gets exactly 3 reminders."""
    days_sent = []

    async def fake_warning(**kw):
        days_sent.append(kw["days_left"])

    monkeypatch.setattr(subscription_jobs, "send_trial_ending_warning", fake_warning)
    first_night = datetime(2026, 12, 20, 0, 0, tzinfo=timezone.utc)
    ends_at = first_night + timedelta(days=8, hours=end_hour, minutes=end_minute)
    sub = SimpleNamespace(ends_at=ends_at, status=SubscriptionStatus.trial,
                          tenant=SimpleNamespace(email="o@a.co", name="Test Agency"))
    for night in range(10):
        now = first_night + timedelta(days=night)
        # the database query: ends within 7.5 days and hasn't ended
        due = now < ends_at <= now + timedelta(days=7, hours=12)
        await subscription_jobs._handle_trial_ending_warnings(_Db([sub] if due else []), now)
    assert days_sent == [7, 3, 1]


def test_money_in_emails_has_thousands_separators():
    from app.services._email.templates import _format_currency

    assert _format_currency("45000.00", "KES") == "KES 45,000"
    assert _format_currency("1234.5", "USD") == "USD 1,234.50"
    assert _format_currency("n/a", "KES") == "KES n/a"


@pytest.mark.asyncio
async def test_partnership_emails_are_signed_by_the_agency_security_ones_by_the_brand(monkeypatch):
    from app.partners import emails as partner_emails

    out = []

    async def fake_send(to, subject, html):
        out.append({"subject": subject, "html": html})
        return True

    monkeypatch.setattr(partner_emails, "_send", fake_send)
    agency = Agency("Test Agency", email="bookings@testagency.co.ke")
    await partner_emails.send_partner_invite_email("p@x.co", "Paul Kamau", agency, "tok", "8 January 2027")
    await partner_emails.send_partner_contract_email("p@x.co", "Paul Kamau", agency, "signed")
    await partner_emails.send_partner_contract_email("p@x.co", "Paul Kamau", "Plain Name Agency", "ready")
    await partner_emails.send_partner_login_code_email("p@x.co", "Paul Kamau", "123456", 10)
    invite, signed, plain, code = out
    assert "The Test Agency team" in invite["html"] and "mailto:bookings@testagency.co.ke" in invite["html"]
    assert signed["subject"] == "Your partnership contract with Test Agency is signed"
    assert "The Plain Name Agency team" in plain["html"]  # a bare name still works
    assert code["subject"] == "123456 is your partner sign-in code"
    assert "The Rental Garage team" in code["html"]
