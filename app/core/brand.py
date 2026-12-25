"""Which brand an email or link carries: Rental Garage, or an agency on its own address.

Royride Car Hire uses the app on its own address, app.royride.com (white-label).
A request coming from that address (the browser's Origin header) makes every
email it triggers show Royride, and every app link it builds point back to
app.royride.com. Anything else is Rental Garage.

Only addresses listed in _BY_ORIGIN count, so a caller can never get its own
address into an email: an unknown Origin just means Rental Garage.

Rental Garage's own emails to agencies (subscription billing, commission) are
marked @platform_email, so they always say Rental Garage.

The frontend has the same list in src/lib/site-brand.ts.
"""
from __future__ import annotations

import functools
from contextlib import contextmanager
from contextvars import ContextVar, Token
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Iterator, Optional, TypeVar

from app.core.config import get_settings


@dataclass(frozen=True)
class Brand:
    key: str
    name: str
    #: The name in two parts; the second is drawn in the brand colour.
    wordmark: tuple[str, str]
    initials: str
    tagline: str
    #: The app address for links. None: the FRONTEND_URL setting.
    app_url: Optional[str] = None
    #: The brand's own logo, at a public address (email images must be public). None: initials.
    #: Emails show it on a dark header.
    logo_url: Optional[str] = None
    #: Logo height in emails (px), and corner rounding (for logos on their own white box).
    logo_height: int = 40
    logo_radius: int = 12
    #: Logo width at that height (px). Some email apps (Outlook) need it to scale the image.
    logo_width: Optional[int] = None
    #: Logo for the emails' light footer (dark letters). None: the name in text.
    footer_logo_url: Optional[str] = None
    #: Background padding baked into the email logo image (display px), so in apps that
    #: darken emails it shows as a neat chip. The header padding is reduced by the same amount.
    logo_inset: int = 0
    #: Logo for mail apps that show the email's own dark version (Apple Mail, Outlook), made
    #: the same size as logo_url. None: no dark version, the email stays light everywhere.
    logo_dark_url: Optional[str] = None
    #: Sending address (must be a verified domain in Resend). None: the FROM_EMAIL setting.
    from_email: Optional[str] = None
    #: Email header background: the colour the logo was made for.
    email_header_bg: str = "#FFFFFF"
    #: Email button and link colour, and the top line (accent to accent_end).
    accent: str = "#7C3AED"
    accent_end: Optional[str] = None

    @property
    def is_platform(self) -> bool:
        return self.key == PLATFORM.key


PLATFORM = Brand(
    key="rental-garage",
    name="Rental Garage",
    wordmark=("Rental", "Garage"),
    initials="RG",
    tagline="Enterprise Fleet Management",
    # Served by the frontend (public/brand/rental-garage/wordmark-email.png, 898×182): the
    # light-mode wordmark on the cream header colour with 8px of it around, baked in, so it
    # stays readable when mail apps darken emails. The same image sits in the footer, on cream.
    logo_url="https://app.rentalgarage.co.ke/brand/rental-garage/wordmark-email.png",
    logo_height=40,
    logo_width=197,
    logo_radius=8,
    logo_inset=8,
    footer_logo_url="https://app.rentalgarage.co.ke/brand/rental-garage/wordmark-email.png",
    logo_dark_url="https://app.rentalgarage.co.ke/brand/rental-garage/wordmark-email-dark.png",
    email_header_bg="#F7F4F0",
    accent="#7C3AED",
    accent_end="#D97706",
)

ROYRIDE = Brand(
    key="royride",
    name="Royride Car Hire",
    wordmark=("Roy", "ride"),
    initials="RR",
    tagline="Car Hire",
    app_url="https://app.royride.com",
    # Served by the frontend (public/brand/royride/wordmark-email.png, 716×242): the logo with
    # its white margins trimmed, then 8px of white around it.
    logo_url="https://app.royride.com/brand/royride/wordmark-email.png",
    logo_height=44,
    logo_width=130,
    logo_radius=8,
    logo_inset=8,
    # royride.com is verified in Resend.
    from_email="noreply@royride.com",
    email_header_bg="#FFFFFF",
    accent="#005B7F",
    accent_end="#8E8E93",
)

_BY_ORIGIN = {
    "https://app.royride.com": ROYRIDE,
}

_current: ContextVar[Brand] = ContextVar("brand", default=PLATFORM)


def brand_for_origin(origin: Optional[str]) -> Brand:
    key = (origin or "").strip().lower().rstrip("/")
    return _BY_ORIGIN.get(key, PLATFORM)


def current_brand() -> Brand:
    return _current.get()


def use_brand_for_request(origin: Optional[str]) -> Token:
    """Set the brand for this request (and the emails it sends afterwards)."""
    return _current.set(brand_for_origin(origin))


def reset_brand(token: Token) -> None:
    _current.reset(token)


@contextmanager
def platform_brand() -> Iterator[Brand]:
    """For Rental Garage's own emails to agencies: always Rental Garage."""
    token = _current.set(PLATFORM)
    try:
        yield PLATFORM
    finally:
        _current.reset(token)


_F = TypeVar("_F", bound=Callable[..., Awaitable[Any]])


def platform_email(send: _F) -> _F:
    """Mark an email as Rental Garage's own (billing, commission): never white-labelled."""

    @functools.wraps(send)
    async def wrapper(*args: Any, **kwargs: Any) -> Any:
        with platform_brand():
            return await send(*args, **kwargs)

    return wrapper  # type: ignore[return-value]


def app_url(path: str = "") -> str:
    """An app link for the current brand, e.g. app_url("/login")."""
    brand = current_brand()
    base = (brand.app_url or get_settings().frontend_url).rstrip("/")
    return f"{base}{path}"
