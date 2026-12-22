"""Partner money statements. Pure functions: no database, no I/O.

What a partner is owed for a payout cycle:

    expected payout = brought forward            (unpaid balance of earlier cycles)
                    + earned in this cycle       (finished 24-hour blocks)
                    - deductions for this cycle
                    - payouts already made for this cycle

Earnings come from two places, and each trip day (or monthly-rate car day) is
counted exactly once:

* recorded earnings in the ledger (written by the system job), and
* finished blocks the job hasn't recorded yet, computed live from the trip, and
  monthly-rate days it hasn't recorded yet (app.partners.monthly).

A recorded day is never recomputed, even if it was later reversed: the
reversal is the agency's correction and must stick.

Blocks still running are reported as "earning now" and never counted as owed.
Reversal entries cancel the entry they point at; both drop out of all totals.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from typing import Iterable, Optional

from app.partners.cycles import PayoutCycle
from app.partners.earnings import DAILY_RATE_TYPE, earning_blocks
from app.partners.end_reasons import is_fault_end
from app.partners.monthly import MonthlyDay

ZERO = Decimal("0.00")


@dataclass(frozen=True)
class TripFacts:
    trip_id: int
    started_at: datetime
    ended_at: Optional[datetime]
    rate: Optional[Decimal]
    rate_type: Optional[str]
    end_reason: Optional[str] = None


@dataclass(frozen=True)
class EntryFacts:
    id: int
    entry_type: str  # "earning" | "deduction" | "payout"
    amount: Decimal
    period_date: Optional[date]
    trip_id: Optional[int] = None
    day_index: Optional[int] = None
    reverses_entry_id: Optional[int] = None
    assignment_id: Optional[int] = None


@dataclass(frozen=True)
class CycleStatement:
    cycle: PayoutCycle
    brought_forward: Decimal
    earned: Decimal
    earned_days: int
    earning_now: Decimal
    earning_now_days: int
    deductions: Decimal
    payouts: Decimal
    # Trips that can't earn because no daily rate was set when they started.
    trips_without_rate: tuple[int, ...] = field(default_factory=tuple)
    # The same money split by how it was earned, so each partner sees what fits them.
    trip_earned: Decimal = Decimal("0.00")
    trip_days: int = 0
    monthly_earned: Decimal = Decimal("0.00")
    monthly_earning_now: Decimal = Decimal("0.00")
    personal_use: Decimal = Decimal("0.00")  # personal-use charges, part of ``deductions``

    @property
    def expected_payout(self) -> Decimal:
        return self.brought_forward + self.earned - self.deductions - self.payouts


@dataclass(frozen=True)
class _Earning:
    on: date
    amount: Decimal
    cleared: bool
    monthly: bool = False


def _effective_entries(entries: list[EntryFacts]) -> list[EntryFacts]:
    reversed_ids = {e.reverses_entry_id for e in entries if e.reverses_entry_id is not None}
    return [e for e in entries if e.reverses_entry_id is None and e.id not in reversed_ids]


def _earnings(
    trips: Iterable[TripFacts], entries: list[EntryFacts], now: datetime, monthly: Iterable[MonthlyDay] = ()
) -> tuple[list[_Earning], list[int]]:
    recorded_slots = {
        (e.trip_id, e.day_index)
        for e in entries
        if e.entry_type == "earning" and e.reverses_entry_id is None and e.trip_id is not None
    }
    recorded_monthly = {
        (e.assignment_id, e.period_date)
        for e in entries
        if e.entry_type == "earning" and e.reverses_entry_id is None and e.assignment_id is not None
    }
    result = [
        _Earning(on=e.period_date, amount=e.amount, cleared=True, monthly=e.assignment_id is not None)
        for e in _effective_entries(entries)
        if e.entry_type == "earning" and e.period_date is not None
    ]
    for day in monthly:
        if day.amount > 0 and (day.assignment_id, day.on) not in recorded_monthly:
            result.append(_Earning(on=day.on, amount=day.amount, cleared=day.cleared, monthly=True))
    without_rate: list[int] = []
    for trip in trips:
        if (trip.rate_type or DAILY_RATE_TYPE) != DAILY_RATE_TYPE:
            continue  # a monthly-rate car's trips earn nothing themselves: its days do
        if trip.rate is None:
            without_rate.append(trip.trip_id)
            continue
        blocks = earning_blocks(
            trip.started_at, trip.ended_at, now, ended_for_fault=is_fault_end(trip.end_reason)
        )
        for block in blocks:
            if (trip.trip_id, block.index) in recorded_slots:
                continue
            result.append(_Earning(on=block.local_date, amount=Decimal(trip.rate), cleared=block.cleared))
    return result, without_rate


def _personal_charges(entries: list[EntryFacts], monthly: list[MonthlyDay]) -> list[EntryFacts]:
    """Personal-use charges the job hasn't recorded yet, for days that are over.
    A recorded charge is never recomputed, even if the agency reversed it."""
    recorded = {
        (e.assignment_id, e.period_date)
        for e in entries
        if e.entry_type == "deduction" and e.reverses_entry_id is None and e.assignment_id is not None
    }
    return [
        EntryFacts(id=0, entry_type="deduction", amount=d.charge, period_date=d.on, assignment_id=d.assignment_id)
        for d in monthly
        if d.charge > 0 and d.cleared and (d.assignment_id, d.on) not in recorded
    ]


def _sum(values: Iterable[Decimal]) -> Decimal:
    return sum(values, ZERO).quantize(Decimal("0.01"))


def cycle_statement(
    cycle: PayoutCycle,
    trips: Iterable[TripFacts],
    entries: Iterable[EntryFacts],
    now: datetime,
    monthly: Iterable[MonthlyDay] = (),
) -> CycleStatement:
    entries = list(entries)
    monthly = list(monthly)
    earnings, without_rate = _earnings(trips, entries, now, monthly)
    money = _effective_entries(entries)

    def before(day: Optional[date]) -> bool:
        return day is not None and day < cycle.start

    def within(day: Optional[date]) -> bool:
        return day is not None and cycle.contains(day)

    cleared = [e for e in earnings if e.cleared]
    running = [e for e in earnings if not e.cleared and within(e.on)]
    deductions = [e for e in money if e.entry_type == "deduction"] + _personal_charges(entries, monthly)
    payouts = [e for e in money if e.entry_type == "payout"]

    brought_forward = (
        _sum(e.amount for e in cleared if before(e.on))
        - _sum(e.amount for e in deductions if before(e.period_date))
        - _sum(e.amount for e in payouts if before(e.period_date))
    )
    earned_now = [e for e in cleared if within(e.on)]
    trip_now = [e for e in earned_now if not e.monthly]
    in_cycle_deductions = [e for e in deductions if within(e.period_date)]

    return CycleStatement(
        cycle=cycle,
        brought_forward=brought_forward,
        earned=_sum(e.amount for e in earned_now),
        earned_days=len(earned_now),
        earning_now=_sum(e.amount for e in running),
        earning_now_days=len(running),
        deductions=_sum(e.amount for e in in_cycle_deductions),
        payouts=_sum(e.amount for e in payouts if within(e.period_date)),
        trips_without_rate=tuple(sorted(without_rate)),
        trip_earned=_sum(e.amount for e in trip_now),
        trip_days=len(trip_now),
        monthly_earned=_sum(e.amount for e in earned_now if e.monthly),
        monthly_earning_now=_sum(e.amount for e in running if e.monthly),
        personal_use=_sum(e.amount for e in in_cycle_deductions if e.assignment_id is not None),
    )
