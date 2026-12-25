# app/services/_email/commission.py
"""The daily commission statement for pay-as-you-go agencies.

It gets firmer as the lock comes closer:
- more than 2 days to go: a plain statement
- 1–2 days: a reminder with what the lock means
- 0 days: the account is paused for new work until it's paid
"""
from decimal import Decimal
from html import escape

from app.core.brand import app_url, platform_email
from app.services._email.client import _send
from app.services._email.templates import _premium_template, facts, notice


@platform_email
async def send_commission_statement(
    to: str,
    tenant_name: str,
    trip_count: int,
    total: Decimal,
    days_until_lock: int,
    paybill: str | None = None,
    account_number: str | None = None,
    account_name: str | None = None,
) -> bool:
    amount = f"KES {total:,.2f}"
    trips = f"{trip_count} trip{'' if trip_count == 1 else 's'}"
    when = "tomorrow" if days_until_lock == 1 else f"in {days_until_lock} days"

    if days_until_lock <= 0:
        title = "New work is paused until commission is paid"
        subject = f"Action needed: {amount} commission is overdue"
        preview = "Your records are safe. Pay to pick up where you left off."
        intro = (
            f"<p>The commission for {trips} is now overdue, so we've paused new work on your account: "
            "new bookings, trips, clients and cars.</p>"
        )
        warning = notice(
            "Nothing is lost",
            "You can still see everything. As soon as we confirm your payment, it all opens up again.",
            tone="danger",
        )
        cta = "Pay now"
    elif days_until_lock <= 2:
        title = f"Commission due {when}"
        subject = f"Reminder: {amount} commission due {when}"
        preview = f"Pay by {when} to keep taking bookings."
        intro = f"<p>A quick reminder: the commission for {trips} is due {when}.</p>"
        warning = notice(
            "If it isn't paid in time",
            "New bookings, trips, clients and cars are paused until it's paid. You'll still see everything.",
            tone="warning",
        )
        cta = "Pay now"
    else:
        title = "Your commission statement"
        subject = f"Your commission statement: {amount} for {trips}"
        preview = f"{amount} for {trips}. Due {when}."
        intro = f"<p>Here's the commission for {trips} handled through Rental Garage so far. It's due {when}.</p>"
        warning = ""
        cta = "View and pay"

    pay_rows = [("Pay with", f"M-Pesa PayBill {paybill}" if paybill else ""),
                ("Account number", account_number or ""),
                ("Account name", account_name or "")]
    how_to_pay = (
        "<p>To pay:</p>" + facts(pay_rows)
        if paybill and account_number
        else "<p>You'll find the payment details on the Commission page.</p>"
    )
    body = (
        f"<p>Hi {escape(tenant_name)},</p>"
        + intro
        + facts([("Trips", str(trip_count)), ("Amount due", amount)])
        + warning
        + how_to_pay
    )
    return await _send(
        to,
        subject,
        _premium_template(
            title=title,
            body=body,
            cta_text=cta,
            cta_url=app_url("/commission/pay"),
            after_cta='<p style="margin-top: 24px;">Already paid? Thank you. It clears as soon as we confirm it.</p>',
            preview_text=preview,
            signoff=True,
        )
    )
