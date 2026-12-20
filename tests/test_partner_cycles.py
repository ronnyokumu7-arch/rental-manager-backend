"""Payout calendar: the cycle starts on the agreement's start day each month."""
from datetime import date

import pytest

from app.partners.cycles import PayoutCycle, anchor_day_for, cycle_containing, cycles_between


def c(start: date, end: date) -> PayoutCycle:
    return PayoutCycle(start=start, end=end)


def test_cycle_runs_from_start_day_to_same_day_next_month():
    assert cycle_containing(date(2026, 3, 15), date(2026, 3, 2)) == c(date(2026, 3, 2), date(2026, 4, 2))


def test_payday_is_the_anchor_day_every_month():
    cycles = list(cycles_between(date(2026, 3, 2), date(2026, 6, 10)))
    assert [cy.payday for cy in cycles] == [date(2026, 4, 2), date(2026, 5, 2), date(2026, 6, 2), date(2026, 7, 2)]


def test_cycle_includes_its_start_and_excludes_its_payday():
    cycle = cycle_containing(date(2026, 4, 1), date(2026, 3, 2))
    assert cycle.contains(date(2026, 3, 2)) and cycle.contains(date(2026, 4, 1))
    assert not cycle.contains(date(2026, 4, 2))
    assert cycle_containing(date(2026, 4, 2), date(2026, 3, 2)).start == date(2026, 4, 2)


@pytest.mark.parametrize(
    "start, expected_paydays",
    [
        # 31st: shorter months use their last day, then back to the 31st.
        (date(2026, 1, 31), [date(2026, 2, 28), date(2026, 3, 31), date(2026, 4, 30), date(2026, 5, 31)]),
        # 30th across February in a leap year.
        (date(2028, 1, 30), [date(2028, 2, 29), date(2028, 3, 30), date(2028, 4, 30), date(2028, 5, 30)]),
        # 29th in a non-leap February.
        (date(2027, 1, 29), [date(2027, 2, 28), date(2027, 3, 29), date(2027, 4, 29), date(2027, 5, 29)]),
    ],
)
def test_short_months_use_their_last_day_then_return_to_anchor(start, expected_paydays):
    cycles = list(cycles_between(start, expected_paydays[-1] - date.resolution))
    assert [cy.payday for cy in cycles] == expected_paydays


def test_cycles_tile_without_gaps_or_overlaps():
    cycles = list(cycles_between(date(2026, 1, 31), date(2027, 3, 1)))
    for previous, following in zip(cycles, cycles[1:]):
        assert previous.end == following.start
    every_day = {d for cy in cycles for d in _days(cy)}
    assert len(every_day) == sum(len(_days(cy)) for cy in cycles)


def _days(cycle: PayoutCycle) -> list[date]:
    out, d = [], cycle.start
    while d < cycle.end:
        out.append(d)
        d += date.resolution
    return out


def test_agency_payday_override_makes_a_short_first_cycle():
    assert cycle_containing(date(2026, 3, 25), date(2026, 3, 20), payout_day=5) == c(date(2026, 3, 20), date(2026, 4, 5))
    assert cycle_containing(date(2026, 4, 5), date(2026, 3, 20), payout_day=5) == c(date(2026, 4, 5), date(2026, 5, 5))


def test_ended_agreement_closes_the_last_cycle_after_its_end_date():
    cycle = cycle_containing(date(2026, 4, 10), date(2026, 3, 2), ended_on=date(2026, 4, 10))
    assert cycle == c(date(2026, 4, 2), date(2026, 4, 11))
    assert list(cycles_between(date(2026, 3, 2), date(2026, 9, 1), ended_on=date(2026, 4, 10)))[-1] == cycle


def test_days_outside_the_agreement_are_refused():
    with pytest.raises(ValueError):
        cycle_containing(date(2026, 3, 1), date(2026, 3, 2))
    with pytest.raises(ValueError):
        cycle_containing(date(2026, 4, 11), date(2026, 3, 2), ended_on=date(2026, 4, 10))
    with pytest.raises(ValueError):
        anchor_day_for(date(2026, 3, 2), payout_day=32)


def test_nothing_before_the_start():
    assert list(cycles_between(date(2026, 3, 2), date(2026, 3, 1))) == []


def test_crosses_year_end():
    assert cycle_containing(date(2027, 1, 3), date(2026, 12, 15)) == c(date(2026, 12, 15), date(2027, 1, 15))
