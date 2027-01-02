"""Chauffeur (with a driver) pricing, per day (user decisions 2027-01-01 and 2027-01-02).

A chauffeur booking is the car hire plus the driver as an add-on, both per day:
- car: a rate per day, prefilled from the car's daily rate, editable per booking;
- driver: a fee per day, prefilled from the driver's fee, editable per booking.
Days follow the self-drive rule (up to 24 h = 1 day).

A car rate typed LOWER than the car's rate on file is a discount: the booking keeps
the price at the rate on file and its invoices carry the difference as a discount, on
every day, extra days included. A car rate typed HIGHER is simply the price. The
driver fee, lower or higher, is the agreed fee: never a discount.

The agreed rates live in the booking's service_details:
  car_rate       the agreed car rate per day
  car_rate_file  the car's rate on file when it was agreed
  driver_rate    the agreed driver fee per day
  overtime_rate  the agreed driver overtime per hour, for the extra hours
  night_rate     the agreed driver night allowance, per night away
and the counts staff type (user decisions 2027-01-02; the system never counts them):
  extra_hours    hours agreed up front beyond the driver's day
  nights         nights the driver spends away
The driver's fees (per day, overtime, nights) are prefilled from the driver's profile and
are always the agreed fee: never a discount. A client's own driver costs nothing.
Bookings priced per day before overtime_rate was kept charge extra hours at the
driver's overtime fee on file, as before. The old fixed "24-Hour Booking" fee
(accommodation_fee) stays on the bookings that have it.
A chauffeur booking without driver_rate is from before (one "12-hour package" price)
and keeps its old price and behaviour.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.money import whole
from app.services.pricing_selfdrive import compute_billable_days

ZERO = Decimal(0)
RATE_KEYS = ("car_rate", "car_rate_file", "driver_rate", "overtime_rate", "night_rate")
COUNT_KEYS = ("extra_hours", "nights")


@dataclass
class Rates:
    car: Decimal          # agreed car rate per day
    car_file: Decimal     # the car's rate on file when agreed
    driver: Decimal       # agreed driver fee per day
    # None: a booking priced per day before these were kept (left as it was).
    overtime: Optional[Decimal] = None   # agreed overtime per hour
    night: Optional[Decimal] = None      # agreed night allowance per night

    @property
    def car_charged(self) -> Decimal:
        """The car's rate in the price: the agreed one when higher, else the rate on file."""
        return max(self.car, self.car_file)

    @property
    def discount_per_day(self) -> Decimal:
        return max(ZERO, self.car_file - self.car)


def _num(value: Any) -> Decimal:
    try:
        return whole(Decimal(str(value).strip()))
    except (InvalidOperation, ValueError):
        raise ValueError("Type rates in whole shillings, with no commas") from None


def rates(details: Optional[dict]) -> Optional[Rates]:
    """The booking's agreed rates, or None for a chauffeur booking made before per-day pricing."""
    d = details or {}
    if d.get("driver_rate") is None:
        return None
    car_file = _num(d.get("car_rate_file") or 0)
    kept = lambda key: None if d.get(key) in (None, "") else _num(d[key])
    return Rates(car=_num(d.get("car_rate", car_file)), car_file=car_file, driver=_num(d["driver_rate"]),
                 overtime=kept("overtime_rate"), night=kept("night_rate"))


def _count(value: Any, label: str) -> int:
    """A count staff typed (hours, nights): a whole number, 0 or more."""
    if value is None or str(value).strip() == "":
        return 0
    try:
        number = Decimal(str(value).strip())
    except (InvalidOperation, ValueError):
        number = Decimal(-1)
    if number < 0 or number != number.to_integral_value():
        raise ValueError(f"Type the {label} as a whole number")
    return int(number)


def counts(details: Optional[dict]) -> tuple[int, int]:
    """(extra hours, nights away) of a booking."""
    d = details or {}
    return _count(d.get("extra_hours"), "extra hours"), _count(d.get("nights"), "nights away")


def agree(details: Optional[dict], *, car_file: Decimal, driver_file: Decimal,
          overtime_file: Decimal = ZERO, night_file: Decimal = ZERO,
          keep: Optional[Rates] = None, new_car: bool = False) -> dict:
    """service_details with the agreed rates filled in. Rates typed in `details` win;
    otherwise `keep` (the booking's rates so far), otherwise the rates on file.
    new_car: the car changed, so its rate on file is the new car's."""
    d = dict(details or {})
    car_file = whole(car_file)

    def sent(key: str) -> Any:
        value = d.get(key)
        return None if value is None or str(value).strip() == "" else value

    car, driver, overtime, night = (sent(k) for k in ("car_rate", "driver_rate", "overtime_rate", "night_rate"))
    text = lambda v: format(whole(Decimal(v)).normalize(), "f")   # whole shillings, "5000"
    d["car_rate_file"] = text(car_file if keep is None or new_car or car is not None else keep.car_file)
    d["car_rate"] = text(_num(car) if car is not None else (keep.car if keep else car_file))
    d["driver_rate"] = text(_num(driver) if driver is not None else (keep.driver if keep else driver_file))
    # Overtime and nights: typed, else the booking's own, else the driver's. A booking
    # priced before they were kept gets them only when typed (nothing else of it moves).
    for key, typed, kept, on_file in (("overtime_rate", overtime, keep.overtime if keep else None, overtime_file),
                                      ("night_rate", night, keep.night if keep else None, night_file)):
        if typed is not None:
            d[key] = text(_num(typed))
        elif kept is not None or keep is None:
            d[key] = text(kept if kept is not None else on_file)
        else:
            d.pop(key, None)
    for key in ("car_rate", "driver_rate", "overtime_rate", "night_rate"):
        if key in d and Decimal(d[key]) < 0:
            raise ValueError("A rate can't be below zero")
    hours, nights = counts(d)
    for key, value in (("extra_hours", hours), ("nights", nights)):
        if key in d and str(d[key]).strip() != str(value):
            d[key] = value     # "3" typed → 3; an empty box → 0
    return d


def _plural(n: int, word: str) -> str:
    return f"{n} {word}" if n == 1 else f"{n} {word}s"


def _days_text(days: int) -> str:
    return _plural(days, "day")


@dataclass
class Price:
    days: int
    gross: Decimal        # the price before the car discount (what the booking keeps)
    discount: Decimal     # the car discount over all days
    lines: list

    @property
    def charged(self) -> Decimal:
        return self.gross - self.discount


def price(pickup: datetime, ret: datetime, r: Rates, details: Optional[dict], *,
          overtime_rate: Decimal = ZERO) -> Price:
    """Car × days + driver × days + the add-ons kept in service_details."""
    d = details or {}
    days = compute_billable_days(pickup, ret)
    car = whole(r.car_charged * days)
    driver = whole(r.driver * days)
    lines = [{"description": "Car", "quantity": f"{_days_text(days)} × {r.car_charged:,.0f}", "amount": car}]
    if driver > 0:
        lines.append({"description": "Driver", "quantity": f"{_days_text(days)} × {r.driver:,.0f}", "amount": driver})
    gross = car + driver
    hours, nights = counts(d)
    per_hour = r.overtime if r.overtime is not None else whole(Decimal(overtime_rate or 0))
    if hours and per_hour > 0:
        extra = whole(hours * per_hour)
        lines.append({"description": "Extra hours", "quantity": f"{_plural(hours, 'hour')} × {per_hour:,.0f}",
                      "amount": extra})
        gross += extra
    if nights and (r.night or ZERO) > 0:
        away = whole(nights * r.night)
        lines.append({"description": "Driver nights away",
                      "quantity": f"{_plural(nights, 'night')} × {r.night:,.0f}", "amount": away})
        gross += away
    for key, label in (("accommodation_fee", "Driver Accommodation Fee"), ("toll_fees", "Toll Fees"),
                       ("parking_fees", "Parking Fees")):
        fee = _num(d.get(key) or 0)
        if fee < 0:
            raise ValueError(f"{label} can't be below zero")
        if fee > 0:
            lines.append({"description": label, "quantity": "1", "amount": fee})
            gross += fee
    return Price(days=days, gross=whole(gross), discount=whole(r.discount_per_day * days), lines=lines)


def discount_total(details: Optional[dict], days: Optional[int]) -> Decimal:
    """The car discount a booking carries over all its days (0 for older bookings)."""
    r = rates(details)
    return whole(r.discount_per_day * int(days or 0)) if r else ZERO


async def move_discount(db: AsyncSession, booking: Any, diff: Decimal, *, reason: Optional[str] = None) -> None:
    """Add `diff` (or take it back when negative) to the booking's car discount on its
    invoices. The booking's price keeps the rate on file; the newest invoice of the
    booking's price takes the difference. Flush-only; the caller commits."""
    from app.models.invoices import Invoice, InvoiceStatus
    from app.services.invoices import calculate_invoice_adjustment, restatus_after_price_change

    diff = whole(diff)
    if diff == 0:
        return
    docs = (await db.execute(
        select(Invoice).where(
            Invoice.booking_id == booking.id, Invoice.tenant_id == booking.tenant_id,
            Invoice.status != InvoiceStatus.void,
            Invoice.invoice_kind.notin_(("deposit", "extras", "cancellation")),
        ).order_by(Invoice.created_at.desc(), Invoice.id.desc()).with_for_update()
    )).scalars().all()
    real = [i for i in docs if i.doc_type == "invoice"]
    pool = real or [i for i in docs if i.doc_type == "quotation"]
    if not pool:
        return
    def shift(target: Any, amount: Decimal) -> None:
        gross = Decimal(target.amount_due or 0) + Decimal(target.discount_amount or 0)
        new_due = max(ZERO, Decimal(target.amount_due or 0) - amount)
        target.amount_due, target.discount_amount, target.discount_percent = \
            calculate_invoice_adjustment(gross, new_due)
        if Decimal(target.discount_amount) > 0 and reason:
            target.discount_reason = target.discount_reason or reason
        restatus_after_price_change(target)

    if diff > 0:
        # More discount: the newest invoice with money still to pay, else the newest.
        target = next((i for i in pool if Decimal(i.amount_due or 0) > Decimal(i.amount_paid or 0)), pool[0])
        shift(target, min(diff, Decimal(target.amount_due or 0)))
        return
    # Less discount: taken back from the invoices that carry some, newest first.
    left = -diff
    for inv in pool:
        if left <= 0:
            break
        take = min(left, Decimal(inv.discount_amount or 0))
        if take > 0:
            shift(inv, -take)
            left -= take


def discount_reason(r: Rates, currency: str = "KES") -> str:
    return f"Agreed car rate {currency} {r.car:,.0f} a day"
