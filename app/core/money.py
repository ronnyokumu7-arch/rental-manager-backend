"""Prices are whole shillings (user decision 2026-12-31).

A price someone types is refused when it has cents (WholeMoney), and one the
system works out is rounded to the shilling (whole). Money that really moved
(payments, refunds) and partner earnings keep their cents: a payment is recorded
as it came in, and a month's pay split by days must add up exactly. The one
exception is a payment a client reports on the public invoice page: whole
shillings, unless it clears an old balance that still has cents.
"""
from __future__ import annotations

from decimal import Decimal, ROUND_HALF_UP
from typing import Annotated, Any, Optional

from pydantic import AfterValidator

ONE = Decimal("1")
NO_CENTS = "Use whole shillings, without cents."


def whole(value: Any) -> Decimal:
    """To the nearest shilling, half up. Keeps two decimals in how it reads (4000.00)."""
    return Decimal(value or 0).quantize(ONE, rounding=ROUND_HALF_UP).quantize(Decimal("0.01"))


def has_cents(value: Decimal) -> bool:
    return Decimal(value) != Decimal(value).to_integral_value()


def without_cents(value: Optional[Decimal]) -> Optional[Decimal]:
    if value is not None and has_cents(value):
        raise ValueError(NO_CENTS)
    return value


WholeMoney = Annotated[Decimal, AfterValidator(without_cents)]
