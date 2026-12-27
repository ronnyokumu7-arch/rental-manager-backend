# app/services/_email/contact_messages.py
"""Email for a question sent from the landing site's contact form
(app/routers/contact_messages.py).

Everything the visitor typed is escaped: the form is public, so its text is
never trusted as HTML.
"""
import re
from html import escape

from app.core.brand import platform_email
from app.services._email.client import _send
from app.services._email.templates import _premium_template


def _row(label: str, value: str | None) -> str:
    shown = escape(value) if value else "—"
    return f"<tr><td>{label}</td><td>{shown}</td></tr>"


@platform_email
async def send_contact_message_to_admins(
    to: list[str],
    *,
    name: str,
    email: str | None,
    phone: str | None,
    message: str,
) -> bool:
    """Passes a visitor's question on to Rental Garage's super-admins."""
    body = f"""
    <p>Someone sent a question from the website.</p>
    <div class="divider"></div>
    <table class="detail-table">
        {_row("Name", name)}
        {_row("Email", email)}
        {_row("Phone", phone)}
    </table>
    <p style="white-space: pre-line;">{escape(message)}</p>
    <p>{"Press Reply to answer them by email. " if email else ""}This message isn't saved anywhere else.</p>
    """
    # Phone is already checked and saved as +254…; wa.me wants the digits only.
    digits = re.sub(r"\D", "", phone or "")
    whatsapp = f"https://wa.me/{digits}" if digits else ""
    return await _send(
        to,
        f"Website question from {name}",
        _premium_template(
            title="New question from the website",
            body=body,
            preview_text=f"{escape(name)} sent a question from the website.",
            cta_text="Chat on WhatsApp" if whatsapp else "",
            cta_url=whatsapp,
        ),
        reply_to=email or None,
    )
