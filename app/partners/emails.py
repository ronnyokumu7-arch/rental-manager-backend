"""Partner emails. Every value inserted into HTML is escaped."""
from html import escape
from typing import Optional
from urllib.parse import urlencode

from app.core.config import get_settings
from app.core.brand import app_url, current_brand
from app.services._email.client import _send
from app.services._email.templates import BRAND, _premium_template

settings = get_settings()


def partner_link(path: str, **params: str) -> str:
    """Frontend link with safely encoded query parameters."""
    return f"{app_url(path)}?{urlencode(params)}"


async def send_partner_invite_email(
    to: str, full_name: str, agency_name: str, raw_token: str, expires_on: str
) -> bool:
    link = partner_link("/partner/setup", email=to, token=raw_token)
    agency = escape(agency_name)
    body = f"""
    <p>Dear {escape(full_name)},</p>
    <p><strong>{agency}</strong> has invited you to join {current_brand().name} as a vehicle partner.</p>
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
        f"{agency_name} invited you to {current_brand().name}",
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
    <p>We received a request to reset your {current_brand().name} partner password.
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
        f"Reset your {current_brand().name} partner password",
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
    <p>Your {current_brand().name} partner password was just changed, and all your other sessions were signed out.</p>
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


async def send_partner_login_code_email(to: str, full_name: str, code: str, minutes: int) -> bool:
    body = f"""
    <p>Dear {escape(full_name)},</p>
    <p>Use this code to finish signing in to your {current_brand().name} partner account:</p>
    <p style="font-size: 32px; font-weight: 700; letter-spacing: 8px; color: {BRAND['primary']}; text-align: center; margin: 24px 0;">{escape(code)}</p>
    <p>It works once and expires in {minutes} minutes.</p>
    <p>If you didn't just try to sign in, someone knows your password. Change it from
       Settings, or use "Forgot password?" on the sign-in page, and tell your agency.</p>
    """
    return await _send(
        to,
        f"Your partner sign-in code: {code}",
        _premium_template(
            title="Your sign-in code",
            body=body,
            preview_text=f"Your sign-in code is {code}.",
        ),
    )


async def send_partner_new_device_email(
    to: str, full_name: str, device: str, when: str, ip: Optional[str]
) -> bool:
    where = f" from {escape(ip)}" if ip else ""
    body = f"""
    <p>Dear {escape(full_name)},</p>
    <p><strong>{escape(device)}</strong> was just remembered on your {current_brand().name} partner account{where}
       ({escape(when)}). It can sign in without a code for as long as it's used at least once every 7 days.</p>
    <p>If this was you, there's nothing to do.</p>
    <p>If it wasn't, change your password from Settings (or use "Forgot password?" on the sign-in page).
       That forgets every device. Then tell your agency.</p>
    """
    return await _send(
        to,
        "A new device was remembered on your partner account",
        _premium_template(
            title="New device remembered",
            body=body,
            preview_text=f"{device} was remembered on your partner account.",
        ),
    )


async def send_partner_access_link_email(
    to: str, full_name: str, agency_name: str, raw_token: str, expires_on: str
) -> bool:
    """Sent when the agency issues a fresh sign-in link to an existing partner."""
    link = partner_link("/partner/setup", email=to, token=raw_token)
    agency = escape(agency_name)
    body = f"""
    <p>Dear {escape(full_name)},</p>
    <p><strong>{agency}</strong> sent you a new link to get back into your partner account.
       Open it to choose a new password. Your old password no longer works and all
       your previous sessions were signed out.</p>
    <table class="detail-table">
        <tr><td>Sent by</td><td><strong>{agency}</strong></td></tr>
        <tr><td>Link expires</td><td>{escape(expires_on)}</td></tr>
    </table>
    <p>If you didn't ask your agency for this, contact them.</p>
    <p style="font-size: 12px; color: #A8A39E;">
        Or copy this link into your browser:<br>
        <span style="color: {BRAND['primary']}; word-break: break-all;">{escape(link)}</span>
    </p>
    """
    return await _send(
        to,
        f"Your new sign-in link from {agency_name}",
        _premium_template(
            title="Get back into your account",
            body=body,
            cta_text="Choose a New Password",
            cta_url=link,
            preview_text=f"{agency_name} sent you a new sign-in link.",
        ),
    )


async def send_partner_email_changed_email(to_old: str, full_name: str, agency_name: str, new_email: str) -> bool:
    """Sent to the OLD address when the agency changes a partner's email."""
    agency = escape(agency_name)
    body = f"""
    <p>Dear {escape(full_name)},</p>
    <p><strong>{agency}</strong> changed the email on your {current_brand().name} partner account to
       <strong>{escape(new_email)}</strong>. Future sign-in and payout emails go there.</p>
    <p>If you didn't ask for this, contact {agency} immediately.</p>
    """
    return await _send(
        to_old,
        "Your partner account email was changed",
        _premium_template(
            title="Email changed",
            body=body,
            preview_text="The email on your partner account was changed.",
        ),
    )


async def send_partner_confirm_new_email(to_new: str, full_name: str, raw_token: str) -> bool:
    """Sent to the NEW address when a partner asks to change their sign-in email."""
    link = f"{app_url('/partner/confirm-email')}#token={raw_token}"
    body = f"""
    <p>Dear {escape(full_name)},</p>
    <p>You asked to use this address to sign in to your {current_brand().name} partner account.
       Confirm it to finish the change. This link expires in <strong>24 hours</strong>.</p>
    <p style="margin-top: 16px; font-size: 13px; color: #78716C;">
        If you didn't ask for this, ignore this email. Nothing changes unless the link is opened.
    </p>
    <p style="font-size: 12px; color: #A8A39E;">
        Or copy this link into your browser:<br>
        <span style="color: {BRAND['primary']}; word-break: break-all;">{escape(link)}</span>
    </p>
    """
    return await _send(
        to_new,
        "Confirm your new partner sign-in email",
        _premium_template(
            title="Confirm your new email",
            body=body,
            cta_text="Confirm New Email",
            cta_url=link,
            preview_text="Confirm the new email for your partner account.",
        ),
    )


async def send_partner_email_change_requested_email(to_old: str, full_name: str, agency_name: str, new_email: str) -> bool:
    """Sent to the CURRENT address when a partner asks to move to a new email."""
    agency = escape(agency_name)
    body = f"""
    <p>Dear {escape(full_name)},</p>
    <p>Someone signed in to your {current_brand().name} partner account asked to change its sign-in email to
       <strong>{escape(new_email)}</strong>. It only changes once that address confirms it.</p>
    <p>If this wasn't you, <strong>change your password now</strong> (this cancels the request) and
       contact {agency}.</p>
    """
    return await _send(
        to_old,
        "Your partner sign-in email is being changed",
        _premium_template(
            title="Email change requested",
            body=body,
            preview_text="A change to your partner sign-in email was requested.",
        ),
    )


async def send_partner_email_now_changed_email(to_old: str, full_name: str, agency_name: str, new_email: str) -> bool:
    """Sent to the OLD address once the partner confirmed their new email."""
    agency = escape(agency_name)
    body = f"""
    <p>Dear {escape(full_name)},</p>
    <p>Your {current_brand().name} partner account now signs in with <strong>{escape(new_email)}</strong>.
       Emails about your account go there from now on.</p>
    <p>If this wasn't you, contact {agency} immediately.</p>
    """
    return await _send(
        to_old,
        "Your partner sign-in email was changed",
        _premium_template(
            title="Email changed",
            body=body,
            preview_text="Your partner sign-in email was changed.",
        ),
    )


_CONTRACT_EMAIL = {
    "ready": (
        "Your partnership contract from {agency} is ready",
        "Your contract is ready",
        "<p><strong>{agency}</strong> sent you your partnership contract. It sets out how the partnership works: "
        "your cars and daily rates, when you're paid, and what each side looks after.</p>"
        "<p>Read it in your partner account. If you're happy, sign it there. If something needs changing, "
        "ask for changes and {agency} will send an updated version.</p>",
        "Read and Sign",
    ),
    "updated": (
        "{agency} updated your partnership contract",
        "Your contract was updated",
        "<p><strong>{agency}</strong> sent your contract again with changes. Please read it once more, "
        "then sign it or ask for further changes.</p>",
        "Read the New Version",
    ),
    "signed": (
        "Your partnership contract with {agency} is signed",
        "Signed by both sides",
        "<p><strong>{agency}</strong> countersigned your contract, so it is now signed by both sides. "
        "You can read it or download a PDF copy in your partner account at any time.</p>",
        "View My Contract",
    ),
    "addendum_ready": (
        "{agency} sent you an add-on to your contract",
        "An add-on is ready to sign",
        "<p><strong>{agency}</strong> sent you an add-on to your partnership contract. It lists new cars or "
        "new daily rates. Nothing changes until you both sign it.</p>"
        "<p>Read it in your partner account, then sign it or ask for changes.</p>",
        "Read and Sign",
    ),
    "addendum_updated": (
        "{agency} updated the add-on to your contract",
        "The add-on was updated",
        "<p><strong>{agency}</strong> sent the add-on again with changes. Please read it once more, "
        "then sign it or ask for further changes.</p>",
        "Read the New Version",
    ),
    "addendum_signed": (
        "The add-on to your contract with {agency} is signed",
        "Add-on signed by both sides",
        "<p><strong>{agency}</strong> countersigned the add-on, so its changes now apply. "
        "You can read it or download a PDF copy in your partner account at any time.</p>",
        "View My Contract",
    ),
}


async def send_partner_contract_email(to: str, full_name: str, agency_name: str, kind: str) -> bool:
    """Contract ready to sign, updated, or signed by both sides. Links to the portal, never to the contract text."""
    subject, title, paragraph, cta = _CONTRACT_EMAIL[kind]
    agency = escape(agency_name)
    link = app_url("/partner/contract")
    body = f"<p>Dear {escape(full_name)},</p>{paragraph.format(agency=agency)}"
    return await _send(
        to,
        subject.format(agency=agency_name),
        _premium_template(title=title, body=body, cta_text=cta, cta_url=link, preview_text=subject.format(agency=agency_name)),
    )
