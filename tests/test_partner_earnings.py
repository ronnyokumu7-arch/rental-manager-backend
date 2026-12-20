from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pytest

from app.partners.earnings import (
    blocks_in_month,
    earning_blocks,
    trip_earnings,
)

START = datetime(2026, 12, 1, 7, 0, tzinfo=timezone.utc)  # 10:00 Nairobi
RATE = Decimal("3500.00")


def _at(hours: float) -> datetime:
    return START + timedelta(hours=hours)


def test_first_day_counts_as_soon_as_the_trip_starts_but_stays_in_progress():
    blocks = earning_blocks(START, None, _at(1))
    earnings = trip_earnings(RATE, "daily", blocks)

    assert len(blocks) == 1
    assert earnings.cleared_days == 0
    assert earnings.in_progress_days == 1
    assert earnings.in_progress_amount == Decimal("3500.00")


def test_a_day_clears_exactly_when_its_24_hours_pass():
    assert [b.cleared for b in earning_blocks(START, None, _at(24))] == [True]
    # One minute into day two: day two now counts, still in progress.
    blocks = earning_blocks(START, None, _at(24) + timedelta(minutes=1))
    assert [b.cleared for b in blocks] == [True, False]


def test_five_day_trip_grows_one_day_at_a_time():
    for hours, expected_cleared in ((23, 0), (25, 1), (49, 2), (97, 4)):
        earnings = trip_earnings(RATE, "daily", earning_blocks(START, None, _at(hours)))
        assert earnings.cleared_days == expected_cleared
        assert earnings.in_progress_days == 1


def test_trip_ended_partway_through_a_day_earns_that_day_in_full():
    blocks = earning_blocks(START, _at(3 * 24 + 10), _at(200))
    earnings = trip_earnings(RATE, "daily", blocks)

    assert earnings.cleared_days == 4
    assert earnings.in_progress_days == 0
    assert earnings.cleared_amount == Decimal("14000.00")


def test_trip_ended_before_the_next_day_starts_does_not_earn_that_day():
    blocks = earning_blocks(START, _at(48), _at(200))
    assert len(blocks) == 2


def test_late_return_and_extensions_keep_earning():
    blocks = earning_blocks(START, _at(6 * 24 + 2), _at(300))
    assert len(blocks) == 7


def test_trip_ended_at_the_moment_it_started_earns_nothing():
    assert earning_blocks(START, START, _at(5)) == []


def test_future_end_time_does_not_count_time_that_has_not_happened():
    blocks = earning_blocks(START, _at(100), _at(30))
    assert len(blocks) == 2
    assert [b.cleared for b in blocks] == [True, False]


def test_clock_skew_before_start_earns_nothing():
    assert earning_blocks(START, None, _at(-1)) == []


def test_naive_datetimes_are_rejected():
    with pytest.raises(ValueError):
        earning_blocks(datetime(2026, 12, 1, 10), None, _at(1))
    with pytest.raises(ValueError):
        earning_blocks(START, None, datetime(2026, 12, 2, 10))


@pytest.mark.parametrize(
    "rate, rate_type",
    [(None, "daily"), (Decimal("0"), "daily"), (Decimal("-5"), "daily"), (RATE, "monthly"), (RATE, None)],
)
def test_only_positive_daily_rates_earn_per_trip(rate, rate_type):
    earnings = trip_earnings(rate, rate_type, earning_blocks(START, None, _at(50)))
    assert earnings.cleared_amount == Decimal("0.00")
    assert earnings.in_progress_amount == Decimal("0.00")


def test_monthly_totals_use_the_nairobi_date_each_day_started_on():
    # Starts 30 Nov 22:30 Nairobi (19:30 UTC): day 1 belongs to November.
    start = datetime(2026, 11, 30, 19, 30, tzinfo=timezone.utc)
    blocks = earning_blocks(start, start + timedelta(hours=30), start + timedelta(days=5))

    assert len(blocks_in_month(blocks, date(2026, 11, 1))) == 1
    assert len(blocks_in_month(blocks, date(2026, 12, 1))) == 1
