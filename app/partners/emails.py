"""Partner emails. Every value inserted into HTML is escaped.

Emails about the partnership (invite, new sign-in link, email changes, contract) are signed by
the agency and carry its contact details (agency=Agency). Sign-in codes, new devices and
passwords are signed by the brand."""
from html import escape
from typing import Optional, Union
from urllib.parse import urlencode

from app.core.config import get_settings
from app.core.brand import app_url, current_brand
from app.services._email.client import _send
from app.services._email.templates import Agency, _premium_template, code_box, facts, greeting, notice

settings = get_settings()

AgencyLike = Union[Agency, str]


def partner_link(path: str, **params: str) -> str:
    """Frontend link with safely encoded query parameters."""
    return f"{app_url(path)}?{urlencode(params)}"


def _agency(agency: AgencyLike) -> Agency:
    return agency if isinstance(agency, Agency) else Agency(agency or "your agency")


def _after(text: str) -> str:
    return f'<p style="margin-top: 24px;">{text}</p>'


def _reset_notice(agency_text: str = "your agency") -> str:
    return notice(
        "Wasn't you?",
        "Reset your password straight away with <strong>Forgot password?</strong> on the sign-in page. "
        f"That signs you out everywhere and forgets every device. Then let {agency_text} know.",
        tone="warning",
    )


async def send_partner_invite_email(
    to: str, full_name: str, agency: AgencyLike, raw_token: str, expires_on: str
) -> bool:
    a = _agency(agency)
    name = escape(a.name)
    link = partner_link("/partner/setup", email=to, token=raw_token)
    body = (
        greeting(full_name)
        + f"<p><strong>{name}</strong> would like you to join them as a vehicle partner on "
        f"{escape(current_brand().name)}.</p>"
        "<p>Your partner account shows you, any time you like, where your cars are and when they're due back, "
        "what they've earned and when you'll be paid.</p>"
        + facts([("Invited by", a.name), ("Invite works until", expires_on)])
    )
    return await _send(
        to,
        f"{a.name} invited you to partner with them",
        _premium_template(
            title="You're invited to partner with us",
            body=body,
            cta_text="Set up my account",
            cta_url=link,
            after_cta=_after("Weren't expecting this? You can ignore this email. Nothing happens unless you set up the account."),
            preview_text=f"Set up your partner account. The invite works until {expires_on}.",
            signoff=True,
            agency=a,
        ),
    )


async def send_partner_password_reset_email(to: str, full_name: str, raw_token: str) -> bool:
    link = partner_link("/partner/reset-password", email=to, token=raw_token)
    body = (
        greeting(full_name)
        + "<p>We got a request to reset your partner account password. Choose a new one with the button below. "
        "The link works for <strong>1 hour</strong>.</p>"
    )
    return await _send(
        to,
        "Reset your partner password",
        _premium_template(
            title="Reset your password",
            body=body,
            cta_text="Choose a new password",
            cta_url=link,
            after_cta=_after("Didn't ask for this? You can ignore this email. Your password stays as it is."),
            preview_text="Choose a new password. The link works for 1 hour.",
            signoff=True,
        ),
    )


async def send_partner_password_changed_email(to: str, full_name: str) -> bool:
    body = (
        greeting(full_name)
        + "<p>Just letting you know that your partner account password was changed, and we've signed you out "
        "on your other devices.</p>"
        "<p>If this was you, you're all set.</p>"
        + _reset_notice()
    )
    return await _send(
        to,
        "Your partner password was changed",
        _premium_template(
            title="Your password was changed",
            body=body,
            preview_text="If this was you, you're all set. If not, here's what to do.",
            signoff=True,
        ),
    )


async def send_partner_login_code_email(to: str, full_name: str, code: str, minutes: int) -> bool:
    body = (
        greeting(full_name)
        + "<p>Here's your code to finish signing in to your partner account:</p>"
        + code_box(code)
        + f"<p>It works once and runs out in {minutes} minutes. Please don't share it with anyone.</p>"
        + notice(
            "Didn't just try to sign in?",
            "Then someone knows your password. Change it in Settings, or with <strong>Forgot password?</strong> "
            "on the sign-in page, and let your agency know.",
            tone="warning",
        )
    )
    return await _send(
        to,
        f"{code} is your partner sign-in code",
        _premium_template(
            title="Here's your sign-in code",
            body=body,
            preview_text=f"Enter {code} to finish signing in. It runs out in {minutes} minutes.",
            signoff=True,
        ),
    )


async def send_partner_new_device_email(
    to: str, full_name: str, device: str, when: str, ip: Optional[str]
) -> bool:
    body = (
        greeting(full_name)
        + f"<p>We've just remembered <strong>{escape(device)}</strong> on your partner account. It can now sign "
        "in without a code, as long as it's used at least once every 7 days.</p>"
        + facts([("Device", device), ("Where", ip or ""), ("When", when)])
        + "<p>If this was you, you're all set. There's nothing else to do.</p>"
        + _reset_notice()
    )
    return await _send(
        to,
        f"We remembered {device} for your partner account",
        _premium_template(
            title="Was this you?",
            body=body,
            preview_text="If this was you, you're all set. If not, here's what to do.",
            signoff=True,
        ),
    )


async def send_partner_access_link_email(
    to: str, full_name: str, agency: AgencyLike, raw_token: str, expires_on: str
) -> bool:
    """Sent when the agency issues a fresh sign-in link to an existing partner."""
    a = _agency(agency)
    name = escape(a.name)
    link = partner_link("/partner/setup", email=to, token=raw_token)
    body = (
        greeting(full_name)
        + f"<p><strong>{name}</strong> has sent you a fresh link to get back into your partner account. "
        "Open it to choose a new password.</p>"
        + facts([("Sent by", a.name), ("Link works until", expires_on)])
        + notice(
            "For your safety",
            "Your old password no longer works, and you've been signed out everywhere.",
        )
    )
    return await _send(
        to,
        f"Your new sign-in link from {a.name}",
        _premium_template(
            title="Here's your way back in",
            body=body,
            cta_text="Choose a new password",
            cta_url=link,
            after_cta=_after(f"Didn't ask {name} for this? Get in touch with them."),
            preview_text=f"Choose a new password. The link works until {expires_on}.",
            signoff=True,
            agency=a,
        ),
    )


async def send_partner_email_changed_email(to_old: str, full_name: str, agency: AgencyLike, new_email: str) -> bool:
    """Sent to the OLD address when the agency changes a partner's email."""
    a = _agency(agency)
    name = escape(a.name)
    body = (
        greeting(full_name)
        + f"<p><strong>{name}</strong> changed the email on your partner account to "
        f"<strong>{escape(new_email)}</strong>. From now on, sign-in and payout emails go there.</p>"
        + notice("Didn't ask for this?", f"Contact {name} straight away.", tone="danger")
    )
    return await _send(
        to_old,
        "Your partner account email was changed",
        _premium_template(
            title="Your partner email was changed",
            body=body,
            preview_text=f"Your partner emails now go to {new_email}.",
            signoff=True,
            agency=a,
        ),
    )


async def send_partner_confirm_new_email(to_new: str, full_name: str, raw_token: str) -> bool:
    """Sent to the NEW address when a partner asks to change their sign-in email."""
    link = f"{app_url('/partner/confirm-email')}#token={raw_token}"
    body = (
        greeting(full_name)
        + "<p>To start signing in to your partner account with this address, confirm it below. "
        "The link works for <strong>24 hours</strong>.</p>"
    )
    return await _send(
        to_new,
        "Confirm your new partner sign-in email",
        _premium_template(
            title="Confirm your new email",
            body=body,
            cta_text="Confirm this email",
            cta_url=link,
            after_cta=_after("Didn't ask for this? Just ignore this email. Nothing changes unless the link is opened."),
            preview_text="One tap to confirm. The link works for 24 hours.",
            signoff=True,
        ),
    )


async def send_partner_email_change_requested_email(
    to_old: str, full_name: str, agency: AgencyLike, new_email: str
) -> bool:
    """Sent to the CURRENT address when a partner asks to move to a new email."""
    a = _agency(agency)
    body = (
        greeting(full_name)
        + "<p>Someone signed in to your partner account asked to switch its sign-in email to "
        f"<strong>{escape(new_email)}</strong>. It only changes once that address confirms it.</p>"
        "<p>If this was you, you're all set.</p>"
        + notice(
            "Wasn't you?",
            f"Change your password straight away. That cancels the request. Then let {escape(a.name)} know.",
            tone="danger",
        )
    )
    return await _send(
        to_old,
        "Did you ask to change your partner sign-in email?",
        _premium_template(
            title="Did you ask to change your email?",
            body=body,
            preview_text=f"A switch to {new_email} is waiting to be confirmed.",
            signoff=True,
            agency=a,
        ),
    )


async def send_partner_email_now_changed_email(
    to_old: str, full_name: str, agency: AgencyLike, new_email: str
) -> bool:
    """Sent to the OLD address once the partner confirmed their new email."""
    a = _agency(agency)
    body = (
        greeting(full_name)
        + f"<p>Your partner account now signs in with <strong>{escape(new_email)}</strong>, so this is the last "
        "email we'll send to this address.</p>"
        "<p>If this was you, you're all set.</p>"
        + notice("Wasn't you?", f"Contact {escape(a.name)} straight away.", tone="danger")
    )
    return await _send(
        to_old,
        "Your partner sign-in email was changed",
        _premium_template(
            title="Your sign-in email was changed",
            body=body,
            preview_text=f"You'll now sign in with {new_email}.",
            signoff=True,
            agency=a,
        ),
    )


_CONTRACT_EMAIL = {
    "ready": (
        "Your partnership contract from {agency} is ready",
        "Your contract is ready",
        "<p><strong>{agency}</strong> has sent you your partnership contract. It sets out how the partnership "
        "works: your cars and daily rates, when you're paid, and what each side looks after.</p>"
        "<p>Read it in your partner account. If you're happy, sign it there. If something needs changing, "
        "ask for changes and we'll send you an updated version.</p>",
        "Read and sign",
    ),
    "updated": (
        "{agency} updated your partnership contract",
        "Your contract has been updated",
        "<p>We've made the changes and sent your contract again. Please read it once more, then sign it "
        "or ask for further changes.</p>",
        "Read the new version",
    ),
    "signed": (
        "Your partnership contract with {agency} is signed",
        "Signed by both of us",
        "<p>We've countersigned your contract, so it's now signed by both of us. Welcome aboard!</p>"
        "<p>You can read it or download a PDF copy in your partner account at any time.</p>",
        "View my contract",
    ),
    "addendum_ready": (
        "{agency} sent you an add-on to your contract",
        "An add-on is ready to sign",
        "<p><strong>{agency}</strong> has sent you an add-on to your partnership contract. It lists new cars or "
        "new daily rates. Nothing changes until we've both signed it.</p>"
        "<p>Read it in your partner account, then sign it or ask for changes.</p>",
        "Read and sign",
    ),
    "addendum_updated": (
        "{agency} updated the add-on to your contract",
        "The add-on has been updated",
        "<p>We've made the changes and sent the add-on again. Please read it once more, then sign it "
        "or ask for further changes.</p>",
        "Read the new version",
    ),
    "addendum_signed": (
        "The add-on to your contract with {agency} is signed",
        "Add-on signed by both of us",
        "<p>We've countersigned the add-on, so its changes now apply.</p>"
        "<p>You can read it or download a PDF copy in your partner account at any time.</p>",
        "View my contract",
    ),
}


async def send_partner_contract_email(to: str, full_name: str, agency: AgencyLike, kind: str) -> bool:
    """Contract ready to sign, updated, or signed by both sides. Links to the portal, never to the contract text."""
    a = _agency(agency)
    subject, title, paragraph, cta = _CONTRACT_EMAIL[kind]
    body = greeting(full_name) + paragraph.format(agency=escape(a.name))
    return await _send(
        to,
        subject.format(agency=a.name),
        _premium_template(
            title=title,
            body=body,
            cta_text=cta,
            cta_url=app_url("/partner/contract"),
            preview_text=subject.format(agency=a.name),
            signoff=True,
            agency=a,
        ),
    )
