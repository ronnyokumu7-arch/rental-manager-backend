"""Monthly-rate earnings, personal-use charges and lease dates (pure functions)."""
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pytest

from app.core.errors import BadRequestError
from app.partners.cycles import cycle_containing
from app.partners.leases import add_months, check_months, lease_last_day, reminder_due
from app.partners.monthly import MonthlyCar, day_share, earning_days, personal_day_price
from app.partners.statements import EntryFacts, cycle_statement

D = Decimal


def car(**kw):
    base = dict(
        assignment_id=1, vehicle_id=7, monthly_rate=D("45000"), earns_from=date(2027, 1, 10), last_day=None,
        agreement_starts_on=date(2027, 1, 10), payout_day=None, agreement_ended_on=None, lease_ends_on=None,
    )
    base.update(kw)
    return MonthlyCar(**base)


@pytest.mark.parametrize("rate", [D("45000"), D("1000.01"), D("7"), D("99999.99")])
@pytest.mark.parametrize("start", [date(2027, 1, 10), date(2027, 1, 31), date(2027, 2, 1)])
def test_a_full_cycle_adds_up_to_exactly_the_monthly_amount(rate, start):
    cycle = cycle_containing(start, start)
    days = [cycle.start + timedelta(days=i) for i in range((cycle.end - cycle.start).days)]
    assert sum(day_share(rate, d, start, None) for d in days) == rate


def test_part_cycle_is_paid_by_days():
    # 10 Jan -> 10 Feb is 31 days; with the agency for the first 10.
    days = earning_days(car(last_day=date(2027, 1, 19)), today=date(2027, 3, 1))
    assert len(days) == 10
    assert sum(d.amount for d in days) == (D("45000") * 10 / 31).quantize(D("0.01"))


def test_today_is_earning_now_and_the_future_never_counts():
    days = earning_days(car(), today=date(2027, 1, 12))
    assert [(d.on.day, d.cleared) for d in days] == [(10, True), (11, True), (12, False)]


def test_nothing_before_joining_a_signed_partnership():
    assert earning_days(car(earns_from=None), today=date(2027, 2, 1)) == []
    days = earning_days(car(earns_from=date(2027, 1, 20)), today=date(2027, 1, 22))
    assert days[0].on == date(2027, 1, 20)


def test_stops_at_lease_end_and_partnership_end():
    days = earning_days(car(lease_ends_on=date(2027, 1, 15)), today=date(2027, 3, 1))
    assert days[-1].on == date(2027, 1, 15)
    days = earning_days(car(agreement_ended_on=date(2027, 1, 13)), today=date(2027, 3, 1))
    assert days[-1].on == date(2027, 1, 13)


def test_personal_days_earn_their_share_and_are_charged_the_agency_price():
    personal = {date(2027, 1, 12), date(2027, 1, 13)}
    days = earning_days(car(personal_rate=D("4000")), today=date(2027, 1, 20), personal_days=personal)
    charged = {d.on: d.charge for d in days if d.charge}
    assert charged == {date(2027, 1, 12): D("4000.00"), date(2027, 1, 13): D("4000.00")}
    assert all(d.amount > 0 for d in days)


def test_personal_price_falls_back_to_five_percent():
    # Default since 2026-12-22: 5% of the monthly pay (was monthly / 30).
    assert personal_day_price(D("45000"), None) == D("2250.00")
    assert personal_day_price(D("55000"), None) == D("2750.00")
    assert personal_day_price(D("33333"), None) == D("1666.65")
    assert personal_day_price(D("45000"), D("2500")) == D("2500.00")
    assert personal_day_price(D("45000"), D("0")) == D("2250.00")


def test_statement_counts_monthly_days_and_charges_once():
    start = date(2027, 1, 10)
    cycle = cycle_containing(start, start)
    now = datetime(2027, 1, 15, 9, tzinfo=timezone.utc)
    monthly = earning_days(car(personal_rate=D("3000")), today=date(2027, 1, 15), personal_days={date(2027, 1, 11)})
    s = cycle_statement(cycle, trips=[], entries=[], now=now, monthly=monthly)
    five_days = sum(d.amount for d in monthly if d.cleared)
    assert s.earned == five_days and s.earned_days == 5
    assert s.deductions == D("3000.00")
    assert s.earning_now == monthly[-1].amount

    # Once the job recorded day 10 and the charge for the 11th, they're not counted twice.
    recorded = [
        EntryFacts(id=1, entry_type="earning", amount=monthly[0].amount, period_date=date(2027, 1, 10), assignment_id=1),
        EntryFacts(id=2, entry_type="deduction", amount=D("3000"), period_date=date(2027, 1, 11), assignment_id=1),
    ]
    again = cycle_statement(cycle, trips=[], entries=recorded, now=now, monthly=monthly)
    assert (again.earned, again.deductions) == (s.earned, s.deductions)


def test_a_reversed_charge_is_never_recomputed():
    start = date(2027, 1, 10)
    cycle = cycle_containing(start, start)
    now = datetime(2027, 1, 15, 9, tzinfo=timezone.utc)
    monthly = earning_days(car(), today=date(2027, 1, 15), personal_days={date(2027, 1, 11)})
    entries = [
        EntryFacts(id=2, entry_type="deduction", amount=D("1500"), period_date=date(2027, 1, 11), assignment_id=1),
        EntryFacts(id=3, entry_type="deduction", amount=D("1500"), period_date=date(2027, 1, 11), reverses_entry_id=2),
    ]
    assert cycle_statement(cycle, trips=[], entries=entries, now=now, monthly=monthly).deductions == D("0.00")


def test_lease_dates():
    assert lease_last_day(date(2027, 1, 10), 3) == date(2027, 4, 9)
    assert lease_last_day(date(2027, 1, 31), 1) == date(2027, 2, 27)
    assert lease_last_day(date(2027, 1, 1), 12) == date(2027, 12, 31)
    assert add_months(date(2027, 11, 30), 3) == date(2028, 2, 29)
    for bad in (0, 13, None):
        with pytest.raises(BadRequestError):
            check_months(bad)


@pytest.mark.parametrize(
    "days_left,already,expected",
    [(40, None, None), (30, None, 30), (12, 30, None), (7, 30, 7), (5, None, 7), (3, 7, None), (-1, None, None)],
)
def test_reminders_go_out_once_each(days_left, already, expected):
    assert reminder_due(days_left, already) == expected


# ── contracts carry only the clauses that fit their cars ──────────────────
from app.partners.addendums import _takes_effect, _types_in  # noqa: E402
from app.partners.contract_terms import DEFAULT_CLAUSES, Clause, fitting_clauses  # noqa: E402


def _titles(types):
    return [c.title for c in fitting_clauses(list(DEFAULT_CLAUSES), types)]


def test_daily_only_contract_has_no_monthly_clauses():
    titles = _titles({"daily"})
    assert "Cars on a daily rate" in titles and "How trip days are counted" in titles
    assert "Using a daily-rate car yourself" in titles
    assert not any("monthly" in t.lower() for t in titles)
    assert not any("personal-use price" in c.content or "monthly" in c.content.lower()
                   for c in fitting_clauses(list(DEFAULT_CLAUSES), {"daily"}))


def test_monthly_only_contract_has_no_trip_day_clauses():
    titles = _titles({"monthly"})
    assert "Cars on a monthly rate" in titles and "Using a monthly-rate car yourself" in titles
    assert "How trip days are counted" not in titles and "Cars on a daily rate" not in titles
    assert "Using a daily-rate car yourself" not in titles


def test_mixed_or_empty_contract_has_everything():
    assert _titles({"daily", "monthly"}) == [c.title for c in DEFAULT_CLAUSES]
    assert _titles(set()) == [c.title for c in DEFAULT_CLAUSES]


def test_agency_clauses_and_hidden_clauses():
    own = Clause(None, "Fuel", "Return it full.")
    hidden = Clause("lease", "How long", "x", is_active=False)
    renamed = Clause("trip_days", "Our trip days", "x")  # agency rewording keeps the key
    out = fitting_clauses([own, hidden, renamed], {"monthly"})
    assert out == [own]


def test_types_signed_so_far():
    assert _types_in({"version": 1, "cars": [{"plate": "A"}]}) == {"daily"}
    assert _types_in({"version": 2, "cars": [{"rate_type": "monthly"}]}) == {"monthly"}
    assert _types_in({"version": 2, "cars": [], "rate_changes": [{"new_rate_type": "monthly"}]}) == {"monthly"}


def test_takes_effect_says_only_what_fits():
    only_monthly = _takes_effect({"monthly"}, True, False, False)
    assert "monthly rate earns from that day" in only_monthly and "trip" not in only_monthly
    only_daily = _takes_effect({"daily"}, False, True, True)
    assert "monthly" not in only_daily and "trip already running" in only_daily and "renewed lease" in only_daily


def test_statement_splits_trip_and_monthly_money():
    from app.partners.statements import TripFacts  # noqa: E402
    start = date(2027, 1, 10)
    cycle = cycle_containing(date(2027, 1, 14), start, None)
    now = datetime(2027, 1, 14, 9, 0, tzinfo=timezone.utc)
    monthly = earning_days(car(earns_from=start, personal_rate=D("2000")), date(2027, 1, 14), {date(2027, 1, 12)})
    fields = TripFacts.__dataclass_fields__
    trip_kw = dict(trip_id=5, rate=D("2500"), rate_type="daily", started_at=datetime(2027, 1, 11, 6, tzinfo=timezone.utc),
                   ended_at=datetime(2027, 1, 12, 6, tzinfo=timezone.utc), end_reason=None)
    trip = TripFacts(**{k: v for k, v in trip_kw.items() if k in fields})
    st = cycle_statement(cycle, [trip], [], now, monthly)
    assert st.trip_days == 1 and st.trip_earned == D("2500.00")
    assert st.monthly_earned == sum((d.amount for d in monthly if d.cleared), D("0")).quantize(D("0.01"))
    assert st.earned == st.trip_earned + st.monthly_earned
    assert st.monthly_earning_now > 0 and st.personal_use == D("2000.00") == st.deductions
