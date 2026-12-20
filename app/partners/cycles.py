"""Partner payout calendar. Pure functions: no database, no I/O.

Rule (agreed with product, 2026-12-20):

* A partnership's month runs from the day its agreement went live to the same
  day next month. If it went live on the 2nd, every 2nd is a payday.
* Calendar days are used as they are, whatever the month's length. In months
  without the anchor day (e.g. the 31st), the cycle boundary is that month's
  last day; the next month returns to the anchor day.
* Agencies may later choose their own payday (``payout_day``). The first cycle
  then runs from the start date to the first chosen payday.
* A cycle is ``[start, end)``: it includes ``start`` and stops before ``end``.
  The payday for a cycle is its ``end``. When the agreement ends, the last
  cycle stops after the end date, and that becomes its payday.
"""
from __future__ import annotations

import calendar
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Iterator, Optional


@dataclass(frozen=True)
class PayoutCycle:
    start: date  # first day included
    end: date  # first day NOT included; also the payday

    @property
    def payday(self) -> date:
        return self.end

    @property
    def last_day(self) -> date:
        return self.end - timedelta(days=1)

    def contains(self, day: date) -> bool:
        return self.start <= day < self.end


def _boundary(year: int, month: int, anchor_day: int) -> date:
    """The anchor day in a given month, clamped to the month's last day."""
    return date(year, month, min(anchor_day, calendar.monthrange(year, month)[1]))


def _shift_month(year: int, month: int, delta: int) -> tuple[int, int]:
    index = year * 12 + (month - 1) + delta
    return index // 12, index % 12 + 1


def _boundary_at_or_before(day: date, anchor_day: int) -> date:
    here = _boundary(day.year, day.month, anchor_day)
    if here <= day:
        return here
    return _boundary(*_shift_month(day.year, day.month, -1), anchor_day)


def _boundary_after(day: date, anchor_day: int) -> date:
    here = _boundary(day.year, day.month, anchor_day)
    if here > day:
        return here
    return _boundary(*_shift_month(day.year, day.month, 1), anchor_day)


def anchor_day_for(starts_on: date, payout_day: Optional[int] = None) -> int:
    if payout_day is not None and not 1 <= payout_day <= 31:
        raise ValueError("payout_day must be between 1 and 31")
    return payout_day or starts_on.day


def cycle_containing(
    day: date,
    starts_on: date,
    payout_day: Optional[int] = None,
    ended_on: Optional[date] = None,
) -> PayoutCycle:
    """The payout cycle that ``day`` falls in."""
    if day < starts_on:
        raise ValueError("The day is before the agreement started.")
    if ended_on is not None and day > ended_on:
        raise ValueError("The day is after the agreement ended.")

    anchor = anchor_day_for(starts_on, payout_day)
    start = max(starts_on, _boundary_at_or_before(day, anchor))
    end = _boundary_after(start, anchor)
    if ended_on is not None:
        end = min(end, ended_on + timedelta(days=1))
    return PayoutCycle(start=start, end=end)


def cycles_between(
    starts_on: date,
    until: date,
    payout_day: Optional[int] = None,
    ended_on: Optional[date] = None,
) -> Iterator[PayoutCycle]:
    """Every cycle from the agreement start up to the one containing ``until``."""
    last_day = min(until, ended_on) if ended_on is not None else until
    if last_day < starts_on:
        return
    cycle = cycle_containing(starts_on, starts_on, payout_day, ended_on)
    while True:
        yield cycle
        if cycle.end > last_day:
            return
        cycle = cycle_containing(cycle.end, starts_on, payout_day, ended_on)
