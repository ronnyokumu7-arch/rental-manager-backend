"""The cycles the agency can filter a partner's transactions by."""
from datetime import date
from types import SimpleNamespace

from app.partners.agency.lookups import agreement_cycles


def agreement(starts_on: date, ended_on: date | None = None, payout_day: int | None = None):
    return SimpleNamespace(starts_on=starts_on, ended_on=ended_on, payout_day=payout_day)


def test_cycles_are_newest_first_and_end_with_the_one_containing_today():
    cycles = agreement_cycles(agreement(date(2026, 10, 2)), today=date(2026, 12, 21))
    assert [(c.start, c.end) for c in cycles] == [
        (date(2026, 12, 2), date(2027, 1, 2)),
        (date(2026, 11, 2), date(2026, 12, 2)),
        (date(2026, 10, 2), date(2026, 11, 2)),
    ]
    assert cycles[0].contains(date(2026, 12, 21))


def test_first_day_of_agreement_has_one_cycle():
    cycles = agreement_cycles(agreement(date(2026, 12, 21)), today=date(2026, 12, 21))
    assert [(c.start, c.end) for c in cycles] == [(date(2026, 12, 21), date(2027, 1, 21))]


def test_ended_agreement_stops_at_its_last_cycle():
    cycles = agreement_cycles(agreement(date(2026, 10, 2), ended_on=date(2026, 11, 10)), today=date(2026, 12, 21))
    assert [(c.start, c.end) for c in cycles] == [
        (date(2026, 11, 2), date(2026, 11, 11)),
        (date(2026, 10, 2), date(2026, 11, 2)),
    ]
    assert not any(c.contains(date(2026, 12, 21)) for c in cycles)


def test_chosen_payday_shortens_the_first_cycle():
    cycles = agreement_cycles(agreement(date(2026, 11, 20), payout_day=5), today=date(2026, 12, 21))
    assert [(c.start, c.end) for c in cycles] == [
        (date(2026, 12, 5), date(2027, 1, 5)),
        (date(2026, 11, 20), date(2026, 12, 5)),
    ]
