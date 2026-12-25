# app/services/_email/agency_requests.py
"""Emails for demo requests from the landing site (app/routers/agency_requests.py).

Everything a visitor typed is escaped before it goes into an email: the form is
public, so its text is never trusted as HTML.
"""
from html import escape

from app.core.brand import platform_email
from app.core.config import get_settings
from app.services._email.client import _send
from app.services._email.templates import _premium_template

settings = get_settings()


def _row(label: str, value: str | None) -> str:
    shown = escape(value) if value else "—"
    return f"<tr><td>{label}</td><td>{shown}</td></tr>"


@platform_email
async def send_agency_request_to_admins(
    to: list[str],
    *,
    agency_name: str,
    contact_name: str,
    email: str,
    phone: str,
    fleet_size: str,
    town: str,
    message: str | None,
) -> bool:
    """Tells Rental Garage's super-admins about a new demo request."""
    note = (
        f'<p style="white-space: pre-line;">{escape(message)}</p>' if message else ""
    )
    body = f"""
    <p>A new agency asked for a demo on the website.</p>
    <div class="divider"></div>
    <table class="detail-table">
        {_row("Agency", agency_name)}
        {_row("Name", contact_name)}
        {_row("Email", email)}
        {_row("Phone", phone)}
        {_row("Cars", fleet_size)}
        {_row("Town", town)}
    </table>
    {note}
    <p>Review it in Agency requests: create the agency, or reject it (they won't be told).</p>
    """
    return await _send(
        to,
        f"New demo request: {agency_name}",
        _premium_template(
            title="New demo request",
            body=body,
            cta_text="Review request",
            cta_url=f"{settings.frontend_url.rstrip('/')}/super-admin/agencies?tab=requests",
            preview_text=f"{escape(agency_name)} ({escape(town)}) asked for a demo.",
        ),
    )


@platform_email
async def send_agency_request_received(to: str, *, contact_name: str, agency_name: str) -> bool:
    """Thanks the person who asked for a demo."""
    body = f"""
    <p>Hi {escape(contact_name)},</p>
    <p>Thanks for your interest in Rental Garage. We've received the request for
    <strong>{escape(agency_name)}</strong> and will get back to you shortly to arrange a demo.</p>
    <p>If you didn't ask for this, you can ignore this email.</p>
    """
    return await _send(
        to,
        "We've received your demo request",
        _premium_template(
            title="Request received",
            body=body,
            preview_text="We'll be in touch to arrange your demo.",
        ),
    )
