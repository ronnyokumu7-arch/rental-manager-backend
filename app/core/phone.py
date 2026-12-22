# app/core/phone.py
"""
One standard form for every phone number the system keeps.

People type numbers in many ways: 0712 345 678, 0712-345-678, 712345678,
254712345678, +254 (0) 712 345 678, 00254712345678. All of them are stored
(and therefore shown) as +254712345678.

Kenya is the home country: a number with no country code is read as Kenyan.
A number typed with a + or 00 keeps the country code it was typed with.
"""
import re
from typing import Optional

from sqlalchemy.orm import validates

HOME_CODE = "254"
# Kenyan subscriber numbers (after 254) are 9 digits starting with 7 or 1.
_HOME_SUBSCRIBER = re.compile(r"[17]\d{8}")
# What a search for a phone number looks like: digits and phone punctuation only.
_PHONE_LIKE = re.compile(r"[\d\s+\-().]+")


def normalize_phone(value: Optional[str]) -> Optional[str]:
    """The standard form of a phone number, or None when nothing was typed.

    Text with no digits at all is not a phone number; it is returned as typed
    so nothing is lost.
    """
    if value is None:
        return None
    raw = value.strip()
    if not raw:
        return None
    digits = re.sub(r"\D", "", raw)
    if not digits:
        return raw

    international = raw.startswith("+")
    if not international and digits.startswith("00"):
        international, digits = True, digits[2:]

    if international or digits.startswith(HOME_CODE):
        # +254 (0) 712 345 678: the local 0 does not belong after the code.
        if digits.startswith(HOME_CODE + "0") and len(digits) == 13:
            digits = HOME_CODE + digits[4:]
        return "+" + digits
    if digits.startswith("0"):
        return "+" + HOME_CODE + digits[1:]
    if _HOME_SUBSCRIBER.fullmatch(digits):
        return "+" + HOME_CODE + digits
    return digits


def phone_variants(value: Optional[str]) -> list[str]:
    """Every spelling the same number may have been saved with before numbers
    were standardised: +2547…, 07…, 2547…."""
    canonical = normalize_phone(value)
    if not canonical:
        return []
    variants = {canonical}
    if canonical.startswith("+" + HOME_CODE):
        local = canonical[1 + len(HOME_CODE):]
        variants.add("0" + local)
        variants.add(HOME_CODE + local)
    return sorted(variants)


def phone_search_fragment(term: Optional[str]) -> Optional[str]:
    """For a search that looks like (part of) a phone number, the digits to
    look for inside stored +254… numbers; None when the search is not a number.

    0712 345 → 712345, +254 712 → 254712, 712-345 → 712345.
    """
    if not term:
        return None
    text = term.strip()
    if not _PHONE_LIKE.fullmatch(text):
        return None
    digits = re.sub(r"\D", "", text)
    if len(digits) < 3:
        return None
    if digits.startswith("00"):
        digits = digits[2:]
    if digits.startswith(HOME_CODE + "0"):
        digits = HOME_CODE + digits[4:]
    elif digits.startswith("0"):
        digits = digits[1:]
    return digits or None


def standard_phone_fields(*names: str):
    """Model hook: whatever is assigned to these columns is stored in the
    standard form. Use inside a model class:

        _phones = standard_phone_fields("phone", "next_of_kin_phone")
    """

    @validates(*names)
    def _standardise_phone(self, key, value):
        return normalize_phone(value)

    return _standardise_phone
