# app/services/_email/client_portal.py
"""Emails for the client portal: one-time codes, the portal invite and password reset.

Emails about one agency's portal are signed by that agency (agency=...). The sign-in code
isn't: one client can use several agencies' portals with the same sign-in."""
from html import escape

from app.services._email.client import _send
from app.services._email.templates import Agency, _premium_template, code_box, greeting, notice


def _ignore_it(text: str) -> str:
    return f'<p style="margin-top: 24px;">{text}</p>'


async def send_client_login_code(to: str, code: str, minutes: int) -> bool:
    body = (
        "<p>Hi there,</p>"
        "<p>Here's your code to finish signing in to your client portal:</p>"
        + code_box(code)
        + f"<p>It works once and runs out in {minutes} minutes. Please don't share it with anyone, "
        "not even someone who says they're from your car rental company.</p>"
        + notice(
            "Didn't just try to sign in?",
            "We only send this code after the right email and password, so someone may know your password. "
            "Change it with <strong>Forgot password?</strong> on the sign-in page.",
            tone="warning",
        )
    )
    return await _send(
        to,
        f"{code} is your sign-in code",
        _premium_template(
            title="Here's your sign-in code",
            body=body,
            preview_text=f"Enter {code} to finish signing in. It runs out in {minutes} minutes.",
            signoff=True,
        ),
    )


async def send_client_email_change_code(to: str, code: str, minutes: int, agency: Agency) -> bool:
    body = (
        "<p>Hi there,</p>"
        f"<p>To add this email address to your {escape(agency.name)} client portal, enter this code there:</p>"
        + code_box(code)
        + f"<p>It works once and runs out in {minutes} minutes.</p>"
        "<p>Didn't ask for this? Just ignore this email. Your address won't be added.</p>"
    )
    return await _send(
        to,
        f"{code} confirms your email address",
        _premium_template(
            title="Confirm your email address",
            body=body,
            preview_text=f"Enter {code} in your client portal to confirm this address.",
            signoff=True,
            agency=agency,
        ),
    )


async def send_client_portal_invite(to: str, full_name: str, agency: Agency, link: str, hours: int) -> bool:
    name = escape(agency.name)
    body = (
        greeting(full_name)
        + f"<p><strong>{name}</strong> has set up a client portal for you: one place to see your bookings, "
        "sign contracts, pay invoices and manage your drivers.</p>"
        f"<p>Choose a password to get started. After that, you'll sign in with <strong>{escape(to)}</strong>, "
        "your password and a short code we email you.</p>"
    )
    return await _send(
        to,
        f"{agency.name} has set up your client portal",
        _premium_template(
            title="Your client portal is ready",
            body=body,
            cta_text="Choose my password",
            cta_url=link,
            after_cta=_ignore_it(
                f"This link works for <strong>{hours} hours</strong>. If it runs out, just ask {name} for a new one."
            ),
            preview_text=f"Choose a password and you're in. The link works for {hours} hours.",
            signoff=True,
            agency=agency,
        ),
    )


async def send_client_password_reset(to: str, full_name: str, agency: Agency, link: str) -> bool:
    body = (
        greeting(full_name)
        + f"<p>We got a request to reset the password for your {escape(agency.name)} client portal. "
        "Choose a new one with the button below. The link works for <strong>1 hour</strong>.</p>"
    )
    return await _send(
        to,
        "Reset your client portal password",
        _premium_template(
            title="Reset your password",
            body=body,
            cta_text="Choose a new password",
            cta_url=link,
            after_cta=_ignore_it("Didn't ask for this? You can ignore this email. Your password stays as it is."),
            preview_text="Choose a new password. The link works for 1 hour.",
            signoff=True,
            agency=agency,
        ),
    )
