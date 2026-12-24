# app/services/_email/client_portal.py
"""Emails for the client portal: one-time codes, the portal invite and password reset."""
from html import escape

from app.core.brand import current_brand
from app.services._email.client import _send
from app.services._email.templates import BRAND, _premium_template


def _link_fallback(link: str) -> str:
    return (
        '<p style="font-size: 12px; color: #A8A39E;">Or copy this link into your browser:<br>'
        f'<span style="color: {BRAND["primary"]}; word-break: break-all;">{escape(link)}</span></p>'
    )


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
    portal, or use "Forgot password" on the sign-in page. Never share this code.</p>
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


async def send_client_portal_invite(to: str, full_name: str, agency_name: str, link: str, hours: int) -> bool:
    body = f"""
    <p>Dear {escape(full_name)},</p>
    <p>{escape(agency_name)} has opened a client portal account for you. Use it to see your
       bookings, sign contracts, pay invoices and manage your drivers.</p>
    <p>Choose a password to get started. You'll sign in with this email address
       ({escape(to)}), your password and a code we email you.</p>
    <p>This link expires in <strong>{hours} hours</strong>.</p>
    {_link_fallback(link)}
    """
    return await _send(
        to,
        f"{agency_name} invited you to your client portal",
        _premium_template(
            title="Your client portal",
            body=body,
            cta_text="Set Up My Account",
            cta_url=link,
            preview_text=f"{agency_name} opened a client portal account for you.",
        ),
    )


async def send_client_password_reset(to: str, full_name: str, agency_name: str, link: str) -> bool:
    body = f"""
    <p>Dear {escape(full_name)},</p>
    <p>We received a request to reset the password for your {escape(agency_name)} client portal
       account. This link expires in <strong>1 hour</strong>.</p>
    <p style="margin-top: 16px; font-size: 13px; color: #78716C;">
        If you didn't ask for this, you can ignore this email. Your password won't change.
    </p>
    {_link_fallback(link)}
    """
    return await _send(
        to,
        f"Reset your {current_brand().name} client portal password",
        _premium_template(
            title="Password reset",
            body=body,
            cta_text="Reset My Password",
            cta_url=link,
            preview_text="Reset your client portal password.",
        ),
    )
