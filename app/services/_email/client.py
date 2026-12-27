import asyncio
import logging
from typing import List
import resend

from app.core.brand import current_brand
from app.core.config import get_settings

logger = logging.getLogger(__name__)
settings = get_settings()

# Initialize Resend
resend.api_key = settings.resend_api_key

def _from_name() -> str:
    """Rental Garage's sender name, or the agency's on its own address (white-label)."""
    brand = current_brand()
    return settings.from_name if brand.is_platform else brand.name


def _from_address() -> str:
    """Rental Garage's address (FROM_EMAIL), or the agency's own verified one (e.g. noreply@royride.com)."""
    brand = current_brand()
    return settings.from_email if brand.is_platform else (brand.from_email or settings.from_email)


async def _send(to: str | List[str], subject: str, html: str, reply_to: str | None = None) -> bool:
    """
    Sends an email using Resend.
    Uses asyncio.to_thread to prevent blocking the FastAPI event loop.
    reply_to: where "Reply" goes, when it isn't the sender (e.g. a website visitor).
    """
    try:
        await asyncio.to_thread(
            resend.Emails.send,
            {
                "from": f"{_from_name()} <{_from_address()}>",
                "to": to if isinstance(to, list) else [to],
                "subject": subject,
                "html": html,
                **({"reply_to": reply_to} if reply_to else {}),
            }
        )
        return True
    except Exception as e:
        logger.error(f"Email send failed to {to}: {e}")
        return False
