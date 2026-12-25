from typing import Optional
from app.core.config import get_settings
from app.services._email.client import _send
from html import escape

from app.services._email.templates import _premium_template, greeting, notice

settings = get_settings()


async def send_admin_recovery_notification(
    to: str,
    admin_name: str,
    recovery_link: str,
    tenant_name: str = "Rental Garage"
) -> bool:
    """The link that lets an agency admin get back into a locked-out account."""
    agency = escape(tenant_name)
    body = (
        greeting(admin_name)
        + f"<p>We got a request to recover admin access for <strong>{agency}</strong>. If that was you, "
        "carry on with the button below. The link works for <strong>15 minutes</strong>.</p>"
    )
    after = notice(
        "Didn't ask for this?",
        "Then just ignore this email and don't use the link. Without it, nothing changes, and your "
        "account stays as it is.",
        tone="danger",
    )
    return await _send(
        to,
        f"Recover admin access for {tenant_name}",
        _premium_template(
            title="Recover your admin access",
            body=body,
            cta_text="Recover admin access",
            cta_url=recovery_link,
            after_cta='<div style="margin-top: 24px;">' + after + "</div>",
            preview_text="Carry on with the link inside. It works for 15 minutes.",
            signoff=True,
        )
    )


async def send_sms_otp(
    phone_number: str,
    otp: str,
    tenant_name: str = "Rental Garage"
) -> bool:
    """
    Sends an OTP via SMS (placeholder - integrate with SMS service).
    
    Note: This is a placeholder function. You'll need to integrate with an SMS provider
    like Twilio, Vonage, or Africa's Talking for actual SMS delivery.
    """
    # TODO: Integrate with actual SMS provider
    # Example with Twilio:
    # from twilio.rest import Client
    # client = Client(settings.twilio_account_sid, settings.twilio_auth_token)
    # message = client.messages.create(
    #     body=f"Your {tenant_name} verification code is: {otp}",
    #     from_=settings.twilio_phone_number,
    #     to=phone_number
    # )
    
    # For now, log the OTP and return True (simulate success)
    import logging
    logger = logging.getLogger(__name__)
    logger.info(f"SMS OTP sent to {phone_number}: {otp}")
    
    # If you want to actually send via email as a fallback (useful for testing)
    # Uncomment below to also send OTP via email (for testing purposes)
    # await _send(
    #     settings.admin_email,
    #     f"SMS OTP for {phone_number}",
    #     f"Your verification code is: <strong>{otp}</strong>"
    # )
    
    return True
