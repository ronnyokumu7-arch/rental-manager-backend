"""What a partner is owed per cycle: earnings, deductions, payouts, carry-over."""
from datetime import date, datetime, timedelta
from decimal import Decimal

from app.partners.cycles import PayoutCycle
from app.partners.earnings import PLATFORM_TZ
from app.partners.statements import EntryFacts, TripFacts, cycle_statement

D = Decimal
CYCLE = PayoutCycle(start=date(2026, 3, 2), end=date(2026, 4, 2))


def at(day: date, hour: int = 10) -> datetime:
    return datetime(day.year, day.month, day.day, hour, tzinfo=PLATFORM_TZ)


def trip(trip_id: int, start: datetime, end: datetime | None, rate: str | None = "3000", rate_type="daily") -> TripFacts:
    return TripFacts(trip_id, start, end, D(rate) if rate else None, rate_type)


def test_finished_days_count_and_running_day_is_separate():
    # Started 5 Mar 10:00, still running at 7 Mar 12:00 -> days 1 and 2 finished, day 3 running.
    s = cycle_statement(CYCLE, [trip(1, at(date(2026, 3, 5)), None)], [], now=at(date(2026, 3, 7), 12))
    assert (s.earned, s.earned_days) == (D("6000.00"), 2)
    assert (s.earning_now, s.earning_now_days) == (D("3000.00"), 1)
    assert s.expected_payout == D("6000.00")


def test_trip_ended_before_next_block_does_not_earn_it():
    end = at(date(2026, 3, 6)) + timedelta(hours=23)  # ended within day 2
    s = cycle_statement(CYCLE, [trip(1, at(date(2026, 3, 5)), end)], [], now=at(date(2026, 3, 20)))
    assert (s.earned, s.earned_days, s.earning_now) == (D("6000.00"), 2, D("0.00"))


def test_deductions_and_payouts_for_this_cycle_reduce_expected_payout():
    entries = [
        EntryFacts(1, "deduction", D("1500"), date(2026, 3, 2)),
        EntryFacts(2, "payout", D("2000"), date(2026, 3, 2)),
    ]
    s = cycle_statement(CYCLE, [trip(1, at(date(2026, 3, 5)), at(date(2026, 3, 8)))], entries, now=at(date(2026, 3, 20)))
    assert s.earned == D("9000.00")
    assert (s.deductions, s.payouts) == (D("1500.00"), D("2000.00"))
    assert s.expected_payout == D("5500.00")


def test_unpaid_balance_of_earlier_cycles_is_brought_forward():
    # February cycle: 2 days earned (6000), paid 4000 -> 2000 still owed.
    feb_trip = trip(1, at(date(2026, 2, 10)), at(date(2026, 2, 12)))
    entries = [EntryFacts(1, "payout", D("4000"), date(2026, 2, 2))]
    s = cycle_statement(CYCLE, [feb_trip], entries, now=at(date(2026, 3, 10)))
    assert s.brought_forward == D("2000.00")
    assert s.earned == D("0.00")
    assert s.expected_payout == D("2000.00")


def test_recorded_earnings_are_not_double_counted_with_live_days():
    t = trip(1, at(date(2026, 3, 5)), at(date(2026, 3, 8)))  # 3 days
    recorded = [EntryFacts(10, "earning", D("3000"), date(2026, 3, 5), trip_id=1, day_index=1)]
    s = cycle_statement(CYCLE, [t], recorded, now=at(date(2026, 3, 20)))
    assert (s.earned, s.earned_days) == (D("9000.00"), 3)


def test_reversed_entries_cancel_out():
    entries = [
        EntryFacts(1, "payout", D("5000"), date(2026, 3, 2)),
        EntryFacts(2, "payout", D("5000"), date(2026, 3, 2), reverses_entry_id=1),
        EntryFacts(3, "deduction", D("700"), date(2026, 3, 2)),
    ]
    s = cycle_statement(CYCLE, [], entries, now=at(date(2026, 3, 20)))
    assert (s.payouts, s.deductions) == (D("0.00"), D("700.00"))


def test_reversed_earning_is_not_recomputed_from_the_trip():
    t = trip(1, at(date(2026, 3, 5)), at(date(2026, 3, 6)))  # 1 day
    entries = [
        EntryFacts(10, "earning", D("3000"), date(2026, 3, 5), trip_id=1, day_index=1),
        EntryFacts(11, "earning", D("3000"), date(2026, 3, 5), reverses_entry_id=10),
    ]
    s = cycle_statement(CYCLE, [t], entries, now=at(date(2026, 3, 20)))
    assert (s.earned, s.earned_days) == (D("0.00"), 0)


def test_days_are_attributed_by_the_local_date_the_block_started():
    # Block starts 1 Apr 23:00 Nairobi -> belongs to the March cycle (ends before 2 Apr).
    s = cycle_statement(CYCLE, [trip(1, at(date(2026, 4, 1), 23), None)], [], now=at(date(2026, 4, 3)))
    assert s.earned_days == 1
    nxt = cycle_statement(PayoutCycle(date(2026, 4, 2), date(2026, 5, 2)), [trip(1, at(date(2026, 4, 1), 23), None)], [], now=at(date(2026, 4, 3)))
    # Day 2 began 2 Apr 23:00 and is still running at 3 Apr 10:00.
    assert nxt.brought_forward == D("3000.00")
    assert (nxt.earned_days, nxt.earning_now_days) == (0, 1)


def test_trips_without_a_rate_are_flagged_and_monthly_car_trips_earn_nothing_themselves():
    # A monthly-rate car is paid by its days (app.partners.monthly), not by its trips.
    s = cycle_statement(
        CYCLE,
        [trip(1, at(date(2026, 3, 5)), None, rate=None), trip(2, at(date(2026, 3, 5)), None, rate_type="monthly")],
        [],
        now=at(date(2026, 3, 10)),
    )
    assert s.earned == D("0.00")
    assert s.trips_without_rate == (1,)


def test_overpayment_shows_as_negative_expected_payout():
    entries = [EntryFacts(1, "payout", D("10000"), date(2026, 3, 2))]
    s = cycle_statement(CYCLE, [], entries, now=at(date(2026, 3, 10)))
    assert s.expected_payout == D("-10000.00")
