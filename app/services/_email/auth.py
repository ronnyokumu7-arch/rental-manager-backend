"""Sign-in and account-security emails for agency staff."""
from html import escape
from typing import Optional

from app.core.brand import app_url, current_brand
from app.core.config import get_settings
from app.services._email.client import _send
from app.services._email.templates import _premium_template, code_box, facts, greeting, notice

settings = get_settings()


def _forgot_password_notice(title: str = "Wasn't you?") -> str:
    return notice(
        title,
        "Reset your password straight away with <strong>Forgot password?</strong> on the sign-in page. "
        "We'll sign you out everywhere and forget every device. Then let your agency owner know.",
        tone="warning",
    )


def _ignore_it(text: str) -> str:
    return f'<p style="margin-top: 24px;">{text}</p>'


def _format_ttl(minutes: int) -> str:
    """60 → '1 hour', 120 → '2 hours', else 'X minutes'."""
    if minutes >= 60:
        hours = minutes // 60
        return f"{hours} hour{'s' if hours > 1 else ''}"
    return f"{minutes} minutes"


async def send_welcome_email(
    to: str,
    full_name: str,
    role: str,
    temp_password: Optional[str] = None,
    tenant_name: Optional[str] = None,
) -> bool:
    brand = current_brand().name
    agency = tenant_name or brand
    role_name = role.replace("_", " ").title()
    rows = [("Sign-in email", to), ("Your role", role_name)]
    if temp_password:
        rows.append(("Temporary password", temp_password))
    next_step = (
        "<p>Sign in and choose your own password straight away. The temporary one is only there to get you in.</p>"
        if temp_password
        else "<p>Sign in with the password you chose, and you're ready to go.</p>"
    )
    body = (
        greeting(full_name)
        + f"<p>Welcome aboard! Your {escape(brand)} account for <strong>{escape(agency)}</strong> is ready. "
        "Here's what you'll need to sign in:</p>"
        + facts(rows)
        + next_step
    )
    return await _send(
        to,
        f"Welcome to {agency}: your account is ready",
        _premium_template(
            title="Your account is ready",
            body=body,
            cta_text="Sign in",
            cta_url=app_url("/login"),
            preview_text=f"You've been added to {agency} as {role_name}.",
            signoff=True,
        ),
    )


async def send_password_changed(to: str, full_name: str) -> bool:
    body = (
        greeting(full_name)
        + f"<p>Just letting you know that your {escape(current_brand().name)} password was changed.</p>"
        "<p>If this was you, you're all set. There's nothing else to do.</p>"
        + _forgot_password_notice()
    )
    return await _send(
        to,
        "Your password was changed",
        _premium_template(
            title="Your password was changed",
            body=body,
            preview_text="If this was you, you're all set. If not, here's what to do.",
            signoff=True,
        ),
    )


async def send_login_code_email(to: str, full_name: str, code: str, minutes: int) -> bool:
    brand = current_brand().name
    body = (
        greeting(full_name)
        + "<p>Here's your code to finish signing in:</p>"
        + code_box(code)
        + f"<p>It works once and runs out in {_format_ttl(minutes)}. Please don't share it with anyone.</p>"
        + notice(
            "Didn't just try to sign in?",
            "Then someone knows your password. Reset it with <strong>Forgot password?</strong> on the "
            "sign-in page, and let your agency owner know.",
            tone="warning",
        )
    )
    return await _send(
        to,
        f"{code} is your {brand} sign-in code",
        _premium_template(
            title="Here's your sign-in code",
            body=body,
            preview_text=f"Enter {code} to finish signing in. It runs out in {_format_ttl(minutes)}.",
            signoff=True,
        ),
    )


async def send_new_device_email(to: str, full_name: str, device: str, when: str, ip: Optional[str]) -> bool:
    body = (
        greeting(full_name)
        + f"<p>We've just remembered <strong>{escape(device)}</strong> on your "
        f"{escape(current_brand().name)} account. It can now sign in without a code, as long as it's "
        "used at least once every 7 days.</p>"
        + facts([("Device", device), ("Where", ip or ""), ("When", when)])
        + "<p>If this was you, you're all set. There's nothing else to do.</p>"
        + _forgot_password_notice()
    )
    return await _send(
        to,
        f"We remembered {device} for your account",
        _premium_template(
            title="Was this you?",
            body=body,
            preview_text="If this was you, you're all set. If not, here's what to do.",
            signoff=True,
        ),
    )


async def send_email_change_code_email(to_new: str, full_name: str, code: str, minutes: int) -> bool:
    """My Profile: proves the person can read the new address before it becomes their sign-in."""
    body = (
        greeting(full_name)
        + f"<p>To make <strong>{escape(to_new)}</strong> your new sign-in email, enter this code in My Profile:</p>"
        + code_box(code)
        + f"<p>It works once and runs out in {_format_ttl(minutes)}.</p>"
        "<p>Didn't ask for this? Just ignore this email. Nothing changes without the code.</p>"
    )
    return await _send(
        to_new,
        f"{code} confirms your new sign-in email",
        _premium_template(
            title="Confirm your new email",
            body=body,
            preview_text=f"Enter {code} in My Profile to confirm this address.",
            signoff=True,
        ),
    )


async def send_email_changed_email(to_old: str, full_name: str, new_email: str) -> bool:
    """Sent to the OLD address once the change is done, so a takeover can't go unnoticed."""
    body = (
        greeting(full_name)
        + f"<p>Your {escape(current_brand().name)} sign-in email is now <strong>{escape(new_email)}</strong>, "
        "so this is the last email we'll send to this address.</p>"
        "<p>To keep your account safe, we've signed out your other devices and forgotten any remembered ones.</p>"
        "<p>If this was you, you're all set.</p>"
        + notice(
            "Wasn't you?",
            "Tell your agency owner straight away. They can lock your account and set things right.",
            tone="danger",
        )
    )
    return await _send(
        to_old,
        "Your sign-in email was changed",
        _premium_template(
            title="Your sign-in email was changed",
            body=body,
            preview_text=f"You'll now sign in with {new_email}.",
            signoff=True,
        ),
    )


async def send_password_reset_email(to: str, full_name: str, reset_link: str) -> bool:
    ttl = _format_ttl(settings.password_reset_token_expire_minutes)
    body = (
        greeting(full_name)
        + f"<p>We got a request to reset your {escape(current_brand().name)} password. "
        f"Choose a new one with the button below. The link works for <strong>{ttl}</strong>.</p>"
    )
    return await _send(
        to,
        "Reset your password",
        _premium_template(
            title="Reset your password",
            body=body,
            cta_text="Choose a new password",
            cta_url=reset_link,
            after_cta=_ignore_it("Didn't ask for this? You can ignore this email. Your password stays as it is."),
            preview_text=f"Choose a new password. The link works for {ttl}.",
            signoff=True,
        ),
    )


async def send_password_reset_success(to: str, full_name: str) -> bool:
    body = (
        greeting(full_name)
        + f"<p>Your new {escape(current_brand().name)} password is set. We've signed you out everywhere, "
        "so sign in again with your new password.</p>"
        + _forgot_password_notice("Didn't reset it yourself?")
    )
    return await _send(
        to,
        "Your password has been reset",
        _premium_template(
            title="Your password has been reset",
            body=body,
            cta_text="Sign in",
            cta_url=app_url("/login"),
            preview_text="You can sign in with your new password now.",
            signoff=True,
        ),
    )


async def send_verification_email(to: str, full_name: str, verification_link: str) -> bool:
    body = (
        greeting(full_name)
        + f"<p>Please confirm this is your email address. It keeps your {escape(current_brand().name)} account "
        "safe and makes sure important emails, like sign-in codes, reach you.</p>"
    )
    return await _send(
        to,
        "Please confirm your email address",
        _premium_template(
            title="Confirm your email address",
            body=body,
            cta_text="Confirm my email",
            cta_url=verification_link,
            after_cta=_ignore_it("Didn't expect this? You can ignore this email."),
            preview_text="One tap to confirm your email address.",
            signoff=True,
        ),
    )
