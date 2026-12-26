# app/core/phone.py
"""
One standard form for every phone number the system keeps.

People type numbers in many ways: 0712 345 678, 0712-345-678, 712345678,
254712345678, +254 (0) 712 345 678, 00254712345678. All of them are stored
(and therefore shown) as +254712345678.

Kenya is the home country: a number with no country code is read as Kenyan.
A number typed with a + or 00 keeps the country code it was typed with.

Forms check numbers with check_phone (a clear message for a number that is too
short or too long for its country). Saving only standardises, so an old number
that would fail the check can still be read and saved untouched.
"""
import re
from typing import Optional

import phonenumbers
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
        # The same for any country: +44 (0) 7700 900123 → +447700900123.
        parsed = _parse("+" + digits)
        if parsed is not None and _full_length(parsed):
            return phonenumbers.format_number(parsed, phonenumbers.PhoneNumberFormat.E164)
        return "+" + digits
    if digits.startswith("0"):
        return "+" + HOME_CODE + digits[1:]
    if _HOME_SUBSCRIBER.fullmatch(digits):
        return "+" + HOME_CODE + digits
    return digits


PHONE_HINT = "Enter a full phone number, like 0712 345 678 or +44 7700 900123."


def _parse(value: str) -> Optional["phonenumbers.PhoneNumber"]:
    try:
        return phonenumbers.parse(value, None)
    except phonenumbers.NumberParseException:
        return None


def _full_length(parsed: "phonenumbers.PhoneNumber") -> bool:
    """The right length to call from anywhere. Short numbers that only work
    inside one town ("local only") are not enough to reach someone."""
    result = phonenumbers.is_possible_number_with_reason(parsed)
    return result == phonenumbers.ValidationResult.IS_POSSIBLE


def check_phone(value: Optional[str]) -> Optional[str]:
    """For forms: the standard form of the number typed, None when nothing was
    typed, or ValueError (shown under the field) when it cannot be a phone
    number in its country: too short, too long, or no digits.

    Only the length for the country is checked, not the exact number ranges,
    so new mobile prefixes are never refused before the library learns them.
    """
    phone = normalize_phone(value)
    if phone is None:
        return None
    parsed = _parse(phone) if phone.startswith("+") else None
    if parsed is None or not _full_length(parsed):
        raise ValueError(PHONE_HINT)
    return phone


def require_phone(value: Optional[str]) -> str:
    """check_phone for a number the form must have."""
    phone = check_phone(value)
    if phone is None:
        raise ValueError("Enter a phone number.")
    return phone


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
