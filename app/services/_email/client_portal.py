# app/services/_email/client_portal.py
"""Emails for the client portal: one-time codes."""
from html import escape

from app.services._email.client import _send
from app.services._email.templates import BRAND, _premium_template


def _code_block(code: str) -> str:
    return (
        f'<p style="margin: 24px 0; font-size: 32px; font-weight: 700; letter-spacing: 8px; '
        f'color: {BRAND["ink_primary"]}; font-family: monospace;">{escape(code)}</p>'
    )


async def send_client_login_code(to: str, code: str, minutes: int) -> bool:
    body = f"""
    <p>Use this code to sign in to your client portal:</p>
    {_code_block(code)}
    <p>It expires in {minutes} minutes and works once.</p>
    <p>We only send this code after the right email and password. If you didn't
    just try to sign in, someone may know your password: change it in your client
    portal, or ask your agency to reset it. Never share this code.</p>
    """
    return await _send(
        to,
        f"Your sign-in code: {code}",
        _premium_template(
            title="Your sign-in code",
            body=body,
            preview_text=f"Your sign-in code is {code}",
        ),
    )


async def send_client_email_change_code(to: str, code: str, minutes: int, agency_name: str) -> bool:
    body = f"""
    <p>Enter this code in your {escape(agency_name)} client portal to confirm this email address:</p>
    {_code_block(code)}
    <p>It expires in {minutes} minutes and works once.</p>
    <p>If you didn't ask for this, you can ignore this email: your address won't be added.</p>
    """
    return await _send(
        to,
        f"Confirm your email: {code}",
        _premium_template(
            title="Confirm your email",
            body=body,
            preview_text=f"Your confirmation code is {code}",
        ),
    )
