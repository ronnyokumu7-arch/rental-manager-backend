"""Monthly-rate earnings. Pure functions: no database, no I/O.

Rule (agreed with product, 2026-12-22):

* A car on a monthly rate earns its monthly amount per payout cycle, whether it
  worked or not, paid by the days it was with the agency.
* Each day of a cycle earns an equal share. Shares are rounded so that a full
  cycle adds up to exactly the monthly amount: day k of an N-day cycle earns
  round(M*k/N) - round(M*(k-1)/N).
* A car earns from ``earns_from`` (the day it joined a signed partnership) up to
  the day before it was taken back, and never past the partnership's end or the
  lease's last day.
* Personal use (revised 2026-12-22): an approved PERSONAL-use day still earns its
  share, and the partner is charged the car's personal-use price for it (set by
  the agency in the contract; without one, 5% of the monthly amount, decided
  2026-12-22; cars set up before then had monthly / 30 written onto them). Taking the
  car out of business can cost the agency its best days, so the agency prices it.
  Service days cost nothing.
* A day counts once it is over (Nairobi time). Today is "earning now".
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Iterable, Optional

from app.partners.cycles import cycle_containing

CENT = Decimal("0.01")
MONTHLY_RATE_TYPE = "monthly"


@dataclass(frozen=True)
class MonthlyCar:
    """One monthly-rate assignment and the partnership it belongs to."""

    assignment_id: int
    vehicle_id: int
    monthly_rate: Decimal
    earns_from: Optional[date]  # None: not in a signed partnership yet
    last_day: Optional[date]  # last day with the agency (day before take-back); None while still assigned
    agreement_starts_on: date
    payout_day: Optional[int]
    agreement_ended_on: Optional[date]
    lease_ends_on: Optional[date]
    personal_rate: Optional[Decimal] = None


@dataclass(frozen=True)
class MonthlyDay:
    assignment_id: int
    vehicle_id: int
    on: date
    amount: Decimal
    cleared: bool
    # The personal-use charge for this day, or zero.
    charge: Decimal = Decimal("0.00")


def _round(value: Decimal) -> Decimal:
    return value.quantize(CENT, rounding=ROUND_HALF_UP)


def day_share(monthly_rate: Decimal, day: date, starts_on: date, payout_day: Optional[int]) -> Decimal:
    """What ``day`` earns: its share of the payout cycle it falls in.

    The cycle is the partnership's natural one (an early end doesn't shrink the
    days a share is divided by), so a part cycle is paid exactly by days.
    """
    cycle = cycle_containing(day, starts_on, payout_day)
    days = (cycle.end - cycle.start).days
    k = (day - cycle.start).days + 1
    rate = Decimal(monthly_rate)
    return _round(rate * k / days) - _round(rate * (k - 1) / days)


# Without an agency price, a personal-use day costs this share of the monthly pay.
DEFAULT_PERSONAL_SHARE = Decimal("0.05")


def personal_day_price(monthly_rate: Decimal, personal_rate: Optional[Decimal]) -> Decimal:
    """What one personal-use day costs the partner: the agency's price, or 5% of the monthly pay."""
    if personal_rate is not None and Decimal(personal_rate) > 0:
        return _round(Decimal(personal_rate))
    return _round(Decimal(monthly_rate) * DEFAULT_PERSONAL_SHARE)


def earning_days(car: MonthlyCar, today: date, personal_days: Iterable[date] = ()) -> list[MonthlyDay]:
    """Every day the car has earned so far (cleared) plus today (earning now),
    each with its personal-use charge when it was an approved personal day."""
    if car.earns_from is None or Decimal(car.monthly_rate) <= 0:
        return []
    first = max(car.earns_from, car.agreement_starts_on)
    last = today
    for limit in (car.last_day, car.agreement_ended_on, car.lease_ends_on):
        if limit is not None:
            last = min(last, limit)
    personal = set(personal_days)
    price = personal_day_price(car.monthly_rate, car.personal_rate)
    result = []
    day = first
    while day <= last:
        amount = day_share(car.monthly_rate, day, car.agreement_starts_on, car.payout_day)
        charge = price if day in personal else Decimal("0.00")
        if amount > 0 or charge > 0:
            result.append(MonthlyDay(car.assignment_id, car.vehicle_id, day, amount, day < today, charge))
        day += timedelta(days=1)
    return result


def describe_day(day: date, plate: Optional[str], *, personal: bool = False) -> str:
    """Ledger description shown to the partner: car and day only."""
    when = f"{day.day} {day:%b %Y}"
    what = "Personal use" if personal else "Monthly pay"
    return f"{what} · {plate} · {when}" if plate else f"{what} · {when}"
