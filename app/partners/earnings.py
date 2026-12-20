"""Partner earnings maths. Pure functions: no database, no I/O, no app imports.

Earnings rule (agreed with product, 2026-12-20):

* A trip earns in 24-hour blocks measured from the moment the trip actually
  started (``partner_trips.started_at``), not from the scheduled pickup.
* A block counts in full as soon as it begins. If the agency ends the trip
  before the next block begins, that next block never earns.
* While a trip runs, the current block is "in progress". It clears when its
  24 hours have passed or when the trip ends, whichever comes first.
* Only daily-rate trips earn here. Monthly-rate agreements are handled by
  partner agreements (a later stage).
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Iterable, Optional
from zoneinfo import ZoneInfo

PLATFORM_TZ = ZoneInfo("Africa/Nairobi")
DAY = timedelta(hours=24)
DAILY_RATE_TYPE = "daily"
CENT = Decimal("0.01")


@dataclass(frozen=True)
class EarningBlock:
    """One 24-hour earning block of a trip."""

    index: int  # 1-based day number within the trip
    starts_at: datetime
    ends_at: datetime
    cleared: bool  # False while the block is still running

    @property
    def local_date(self) -> date:
        """Calendar date (Nairobi) the block started on. Used for monthly totals."""
        return self.starts_at.astimezone(PLATFORM_TZ).date()


@dataclass(frozen=True)
class TripEarnings:
    rate: Decimal
    cleared_days: int
    in_progress_days: int

    @property
    def cleared_amount(self) -> Decimal:
        return _money(self.rate * self.cleared_days)

    @property
    def in_progress_amount(self) -> Decimal:
        return _money(self.rate * self.in_progress_days)


def _money(value: Decimal) -> Decimal:
    return value.quantize(CENT, rounding=ROUND_HALF_UP)


def _require_aware(value: datetime, name: str) -> None:
    # Naive datetimes would silently shift by the server's timezone.
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{name} must be timezone-aware")


def earning_blocks(
    started_at: datetime,
    ended_at: Optional[datetime],
    now: datetime,
) -> list[EarningBlock]:
    """Return every block the trip has earned so far, in order."""
    _require_aware(started_at, "started_at")
    _require_aware(now, "now")
    if ended_at is not None:
        _require_aware(ended_at, "ended_at")

    has_ended = ended_at is not None and ended_at <= now
    # Never count time that has not happened yet, even if an end time is in the future.
    cutoff = ended_at if has_ended else now
    elapsed = cutoff - started_at
    if elapsed <= timedelta(0):
        return []

    # Integer ceiling: any started block counts in full.
    count = elapsed // DAY + (1 if elapsed % DAY else 0)

    blocks = []
    for offset in range(count):
        starts_at = started_at + DAY * offset
        ends_at = starts_at + DAY
        cleared = has_ended or ends_at <= now
        blocks.append(EarningBlock(offset + 1, starts_at, ends_at, cleared))
    return blocks


def trip_earnings(
    rate: Optional[Decimal],
    rate_type: Optional[str],
    blocks: Iterable[EarningBlock],
) -> TripEarnings:
    """Total earned (cleared) and in-progress amounts for one trip's blocks."""
    if rate_type != DAILY_RATE_TYPE or rate is None or Decimal(rate) <= 0:
        return TripEarnings(rate=Decimal("0"), cleared_days=0, in_progress_days=0)
    blocks = list(blocks)
    cleared = sum(1 for block in blocks if block.cleared)
    return TripEarnings(
        rate=Decimal(rate),
        cleared_days=cleared,
        in_progress_days=len(blocks) - cleared,
    )


def blocks_in_month(blocks: Iterable[EarningBlock], month: date) -> list[EarningBlock]:
    """Blocks that started in the given calendar month (Nairobi time)."""
    return [
        block
        for block in blocks
        if block.local_date.year == month.year and block.local_date.month == month.month
    ]
