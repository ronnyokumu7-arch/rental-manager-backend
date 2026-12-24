from html import escape
from typing import Optional
from app.core.config import get_settings
from app.services._email.client import _send
from app.core.brand import app_url, current_brand
from app.services._email.templates import _premium_template, BRAND

settings = get_settings()


async def send_welcome_email(
    to: str, 
    full_name: str, 
    role: str, 
    temp_password: Optional[str] = None,
    tenant_name: Optional[str] = None,
) -> bool:
    tenant_name = tenant_name or current_brand().name
    # ✅ Conditionally render the password row only if a temp password is provided
    password_row = ""
    if temp_password:
        password_row = f"""
        <tr>
            <td>Temporary Password</td>
            <td><strong style="font-family: 'JetBrains Mono', monospace; letter-spacing: 0.05em;">{temp_password}</strong></td>
        </tr>
        """

    body = f"""
    <p>Dear {full_name},</p>
    <p><strong>Welcome to {tenant_name}!</strong></p>
    <p>Your account has been created. You're now ready to start managing your fleet operations.</p>
    
    <div class="divider"></div>
    
    <table class="detail-table">
        <tr><td>Email</td><td>{to}</td></tr>
        <tr><td>Role</td><td>{role.replace('_', ' ').title()}</td></tr>
        {password_row}
    </table>
    
    <p>Please log in and change your password immediately. We recommend choosing a strong, unique password.</p>
    """
    return await _send(
        to,
        f"Welcome to {tenant_name}",
        _premium_template(
            title="Welcome!",
            body=body,
            cta_text="Log In Now",
            cta_url=app_url("/login"),
            preview_text="Your account has been created.",
        )
    )


async def send_password_changed(to: str, full_name: str) -> bool:
    body = f"""
    <p>Dear {full_name},</p>
    <p>Your {current_brand().name} password was recently changed.</p>
    <p>If you did not make this change, please contact your administrator immediately.</p>
    """
    return await _send(
        to,
        "Password Changed",
        _premium_template(
            title="Password Changed",
            body=body,
            preview_text="Your password was updated.",
        )
    )


def _format_ttl(minutes: int) -> str:
    """Formats TTL for email display (60 → '1 hour', 120 → '2 hours', else 'X minutes')."""
    if minutes >= 60:
        hours = minutes // 60
        return f"{hours} hour{'s' if hours > 1 else ''}"
    return f"{minutes} minutes"


async def send_login_code_email(to: str, full_name: str, code: str, minutes: int) -> bool:
    body = f"""
    <p>Dear {escape(full_name)},</p>
    <p>Use this code to finish signing in to {current_brand().name}:</p>
    <p style="font-size: 32px; font-weight: 700; letter-spacing: 8px; color: {BRAND['primary']}; text-align: center; margin: 24px 0;">{escape(code)}</p>
    <p>It works once and expires in {minutes} minutes.</p>
    <p>If you didn't just try to sign in, someone knows your password. Reset it with
       "Forgot password?" on the sign-in page, and tell your agency owner.</p>
    """
    return await _send(
        to,
        f"Your {current_brand().name} sign-in code: {code}",
        _premium_template(
            title="Your sign-in code",
            body=body,
            preview_text=f"Your sign-in code is {code}.",
        ),
    )


async def send_new_device_email(to: str, full_name: str, device: str, when: str, ip: Optional[str]) -> bool:
    where = f" from {escape(ip)}" if ip else ""
    body = f"""
    <p>Dear {escape(full_name)},</p>
    <p><strong>{escape(device)}</strong> was just remembered on your {current_brand().name} account{where}
       ({escape(when)}). It can sign in without a code for as long as it's used at least once every 7 days.</p>
    <p>If this was you, there's nothing to do.</p>
    <p>If it wasn't, reset your password now with "Forgot password?" on the sign-in page.
       That signs out and forgets every device. Then tell your agency owner.</p>
    """
    return await _send(
        to,
        "A new device was remembered on your account",
        _premium_template(
            title="New device remembered",
            body=body,
            preview_text=f"{device} was remembered on your account.",
        ),
    )


async def send_email_change_code_email(to_new: str, full_name: str, code: str, minutes: int) -> bool:
    """My Profile: proves the person can read the new address before it becomes their sign-in."""
    body = f"""
    <p>Dear {escape(full_name)},</p>
    <p>Use this code to make this address your {current_brand().name} sign-in email:</p>
    <p style="font-size: 32px; font-weight: 700; letter-spacing: 8px; color: {BRAND['primary']}; text-align: center; margin: 24px 0;">{escape(code)}</p>
    <p>It works once and expires in {minutes} minutes.</p>
    <p>If you didn't ask for this, ignore this email. Nothing changes without the code.</p>
    """
    return await _send(
        to_new,
        f"Confirm your new sign-in email: {code}",
        _premium_template(
            title="Confirm your new email",
            body=body,
            preview_text=f"Your confirmation code is {code}.",
        ),
    )


async def send_email_changed_email(to_old: str, full_name: str, new_email: str) -> bool:
    """Sent to the OLD address once the change is done, so a takeover can't go unnoticed."""
    body = f"""
    <p>Dear {escape(full_name)},</p>
    <p>Your {current_brand().name} sign-in email was changed to <strong>{escape(new_email)}</strong>.
       Every other device was signed out and remembered devices were forgotten.</p>
    <p>If this was you, there's nothing to do.</p>
    <p>If it wasn't, contact your agency owner or {current_brand().name} support straight away.</p>
    """
    return await _send(
        to_old,
        "Your sign-in email was changed",
        _premium_template(
            title="Sign-in email changed",
            body=body,
            preview_text=f"Your sign-in email is now {new_email}.",
        ),
    )


async def send_password_reset_email(to: str, full_name: str, reset_link: str) -> bool:
    # ✅ TTL now matches the actual config value (default 60 min)
    ttl_display = _format_ttl(settings.password_reset_token_expire_minutes)
    
    body = f"""
    <p>Dear {full_name},</p>
    <p>We received a request to reset your {current_brand().name} password.</p>
    <p>Click the button below to set a new password. This link expires in <strong>{ttl_display}</strong>.</p>
    
    <p style="margin-top: 16px; font-size: 13px; color: #78716C;">
        If you did not request a password reset, you can safely ignore this email. Your password will not change.
    </p>
    <p style="font-size: 12px; color: #A8A39E;">
        Or copy this link into your browser:<br>
        <span style="color: {BRAND['primary']}; word-break: break-all;">{reset_link}</span>
    </p>
    """
    return await _send(
        to,
        f"Reset Your {current_brand().name} Password",
        _premium_template(
            title="Password Reset Request",
            body=body,
            cta_text="Reset My Password",
            cta_url=reset_link,
            preview_text="Reset your password securely.",
        )
    )


async def send_password_reset_success(to: str, full_name: str) -> bool:
    body = f"""
    <p>Dear {full_name},</p>
    <p>Your {current_brand().name} password has been successfully reset.</p>
    <p>If you did not make this change, please contact your administrator immediately.</p>
    """
    return await _send(
        to,
        "Your Password Has Been Reset",
        _premium_template(
            title="Password Reset Successful",
            body=body,
            preview_text="Your password was reset successfully.",
        )
    )


async def send_verification_email(to: str, full_name: str, verification_link: str) -> bool:
    body = f"""
    <p>Dear {full_name},</p>
    <p><strong>Welcome to {current_brand().name}!</strong></p>
    <p>To complete your account setup and ensure the security of your data, please verify your email address.</p>
    
    <p style="margin-top: 16px; font-size: 13px; color: #78716C;">
        If you did not request this verification, you can safely ignore this email.
    </p>
    <p style="font-size: 12px; color: #A8A39E;">
        Or copy and paste this link into your browser:<br>
        <span style="color: {BRAND['primary']}; word-break: break-all;">{verification_link}</span>
    </p>
    """
    return await _send(
        to,
        f"Verify Your {current_brand().name} Account",
        _premium_template(
            title="Account Verification",
            body=body,
            cta_text="Verify My Account",
            cta_url=verification_link,
            preview_text="Please verify your email address.",
        )
    )
