"""One way to save agency names, email addresses and websites, however they are typed.

- Agency names are saved in capitals:        "Savanna wheels  ltd" -> "SAVANNA WHEELS LTD"
- People's names: each name starts capital:  "john  DOE" -> "John Doe", "mary-jane o'neil" -> "Mary-Jane O'Neil"
- Email addresses are saved in small letters: " Amina@Gmail.COM "  -> "amina@gmail.com"
- Websites are saved as www.website.com:      "HTTPS://Savanna.co.ke/" -> "www.savanna.co.ke"
- Tax PINs (KRA PIN or a foreign tax ID): no spaces, capitals: " a 009 158579k" -> "A009158579K"

Model hooks (like app.core.phone.standard_phone_fields) apply these on every save:

    _emails = standard_email_fields("email")
    _names = capital_name_fields("name")
"""
import re
from typing import Optional
from urllib.parse import urlsplit

from sqlalchemy.orm import validates

# Country endings that sit under a second level, e.g. savanna.co.ke, shop.com.au.
# A site on one of these with three parts is the bare domain, so it gets "www.".
_SECOND_LEVEL = {"co", "or", "ac", "go", "ne", "sc", "me", "info", "com", "net", "org", "gov", "edu", "mobi"}


def capital_name(value: Optional[str]) -> Optional[str]:
    """Agency names: spaces tidied, all capitals. Empty stays empty."""
    if value is None:
        return None
    return " ".join(value.split()).upper()


def _capital_word(word: str) -> str:
    # Each part of a joined name starts capital: Mary-Jane, O'Neil.
    return re.sub(r"[^\W\d_]+", lambda m: m.group(0)[:1].upper() + m.group(0)[1:].lower(), word)


def person_name(value: Optional[str]) -> Optional[str]:
    """People's names: spaces tidied, every name starts with a capital, the rest small."""
    if value is None:
        return None
    return " ".join(_capital_word(w) for w in value.split())


def standard_email(value: Optional[str]) -> Optional[str]:
    """Email addresses: no spaces around, small letters. Empty stays empty."""
    if value is None:
        return None
    return value.strip().lower()


def tax_pin(value: Optional[str]) -> Optional[str]:
    """Tax PINs: no spaces, capitals. Empty means no PIN."""
    if value is None:
        return None
    return "".join(value.split()).upper() or None


def _is_bare_domain(host: str) -> bool:
    parts = host.split(".")
    if len(parts) == 2:
        return True
    return len(parts) == 3 and len(parts[2]) == 2 and parts[1] in _SECOND_LEVEL


def standard_website(value: Optional[str]) -> Optional[str]:
    """Websites as www.website.com: no https://, small letters, no closing slash.

    A bare domain gets "www." (savanna.co.ke -> www.savanna.co.ke); a site on its
    own sub-domain keeps it (book.savanna.co.ke stays as it is). A page path is kept.
    Anything that is not a web address is left as typed (with the spaces trimmed).
    """
    if value is None:
        return None
    raw = value.strip()
    if not raw:
        return None
    parsed = urlsplit(raw if re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", raw) else f"http://{raw}")
    host = (parsed.hostname or "").strip(".")
    if "." not in host or " " in raw:
        return raw
    if not host.startswith("www.") and _is_bare_domain(host):
        host = f"www.{host}"
    path = parsed.path.rstrip("/")
    tail = path + (f"?{parsed.query}" if parsed.query else "")
    return host + tail


def capital_name_fields(*names: str):
    """Model hook: these columns are saved in capitals (see capital_name)."""

    @validates(*names)
    def _capital_name(self, key, value):
        return capital_name(value)

    return _capital_name


def person_name_fields(*names: str):
    """Model hook: these columns are saved as John Doe (see person_name)."""

    @validates(*names)
    def _person_name(self, key, value):
        return person_name(value)

    return _person_name


def standard_email_fields(*names: str):
    """Model hook: these columns are saved in small letters (see standard_email)."""

    @validates(*names)
    def _standard_email(self, key, value):
        return standard_email(value)

    return _standard_email


def standard_website_fields(*names: str):
    """Model hook: these columns are saved as www.website.com (see standard_website)."""

    @validates(*names)
    def _standard_website(self, key, value):
        return standard_website(value)

    return _standard_website


def tax_pin_fields(*names: str):
    """Model hook: these columns are saved as A009158579K (see tax_pin)."""

    @validates(*names)
    def _tax_pin(self, key, value):
        return tax_pin(value)

    return _tax_pin
