"""Partner emails. Every value inserted into HTML is escaped."""
from html import escape
from urllib.parse import urlencode

from app.core.config import get_settings
from app.services._email.client import _send
from app.services._email.templates import BRAND, _premium_template

settings = get_settings()


def partner_link(path: str, **params: str) -> str:
    """Frontend link with safely encoded query parameters."""
    return f"{settings.frontend_url}{path}?{urlencode(params)}"


async def send_partner_invite_email(
    to: str, full_name: str, agency_name: str, raw_token: str, expires_on: str
) -> bool:
    link = partner_link("/partner/setup", email=to, token=raw_token)
    agency = escape(agency_name)
    body = f"""
    <p>Dear {escape(full_name)},</p>
    <p><strong>{agency}</strong> has invited you to join Rental Garage as a vehicle partner.</p>
    <p>Your partner account lets you list your cars, see where they are and when they're due back,
       and track your earnings and payouts in real time.</p>
    <div class="divider"></div>
    <table class="detail-table">
        <tr><td>Inviting agency</td><td><strong>{agency}</strong></td></tr>
        <tr><td>Invite expires</td><td>{escape(expires_on)}</td></tr>
    </table>
    <p style="font-size: 12px; color: #A8A39E;">
        Or copy this link into your browser:<br>
        <span style="color: {BRAND['primary']}; word-break: break-all;">{escape(link)}</span>
    </p>
    """
    return await _send(
        to,
        f"{agency_name} invited you to Rental Garage",
        _premium_template(
            title="You're invited",
            body=body,
            cta_text="Set Up My Partner Account",
            cta_url=link,
            preview_text=f"{agency_name} invited you to partner with them.",
        ),
    )


async def send_partner_password_reset_email(to: str, full_name: str, raw_token: str) -> bool:
    link = partner_link("/partner/reset-password", email=to, token=raw_token)
    body = f"""
    <p>Dear {escape(full_name)},</p>
    <p>We received a request to reset your Rental Garage partner password.
       This link expires in <strong>1 hour</strong>.</p>
    <p style="margin-top: 16px; font-size: 13px; color: #78716C;">
        If you didn't ask for this, you can ignore this email. Your password won't change.
    </p>
    <p style="font-size: 12px; color: #A8A39E;">
        Or copy this link into your browser:<br>
        <span style="color: {BRAND['primary']}; word-break: break-all;">{escape(link)}</span>
    </p>
    """
    return await _send(
        to,
        "Reset your Rental Garage partner password",
        _premium_template(
            title="Password reset",
            body=body,
            cta_text="Reset My Password",
            cta_url=link,
            preview_text="Reset your partner password.",
        ),
    )


async def send_partner_password_changed_email(to: str, full_name: str) -> bool:
    body = f"""
    <p>Dear {escape(full_name)},</p>
    <p>Your Rental Garage partner password was just changed, and all your other sessions were signed out.</p>
    <p>If this wasn't you, contact your agency immediately.</p>
    """
    return await _send(
        to,
        "Your partner password was changed",
        _premium_template(
            title="Password changed",
            body=body,
            preview_text="Your partner password was changed.",
        ),
    )
