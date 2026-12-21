"""Trips ended early: the car-fault rule and the hourly earnings recorder.

Rule (agreed 2026-12-21): a trip ended early for a car fault earns its last,
unfinished 24-hour day only if at least 12 hours of it had passed. Any other
reason keeps the normal rule: a started day counts in full.
"""
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from app.models.bookings import Booking, EarlyEndReason
from app.partners.cycles import PayoutCycle
from app.partners.earnings import earning_blocks
from app.partners.end_reasons import END_REASON_LABELS, VEHICLE_FAULT, is_fault_end
from app.partners.jobs import TripToRecord, days_to_record, describe_day, ledger_rows
from app.partners.models import PartnerTrip
from app.partners.statements import TripFacts, cycle_statement

START = datetime(2026, 3, 1, 9, 0, tzinfo=timezone.utc)
LATER = START + timedelta(days=30)


def _days(hours_driven: float, *, fault: bool) -> int:
    end = START + timedelta(hours=hours_driven)
    return len(earning_blocks(START, end, LATER, ended_for_fault=fault))


@pytest.mark.parametrize(
    "hours, fault_days, normal_days",
    [
        (3, 0, 1),       # breaks down 3h after pickup: nothing earned
        (11.99, 0, 1),
        (12, 1, 1),      # exactly 12h of the day: counts
        (24, 1, 1),      # ends on a day boundary: nothing unfinished
        (48 + 5, 2, 3),  # 5h into day 3
        (48 + 14, 3, 3), # 14h into day 3
    ],
)
def test_fault_rule_only_drops_a_short_last_day(hours, fault_days, normal_days):
    assert _days(hours, fault=True) == fault_days
    assert _days(hours, fault=False) == normal_days


def test_fault_rule_never_touches_a_running_trip():
    now = START + timedelta(hours=53)
    running = earning_blocks(START, None, now, ended_for_fault=True)
    assert len(running) == 3
    assert [b.cleared for b in running] == [True, True, False]


def test_statement_applies_the_fault_rule():
    cycle = PayoutCycle(start=START.date(), end=(START + timedelta(days=31)).date())
    end = START + timedelta(hours=48 + 5)

    def earned(reason):
        trip = TripFacts(1, START, end, Decimal("3000"), "daily", reason)
        return cycle_statement(cycle, trips=[trip], entries=[], now=LATER).earned

    assert earned(VEHICLE_FAULT) == Decimal("6000.00")
    assert earned("client_ended_early") == Decimal("9000.00")
    assert earned(None) == Decimal("9000.00")


def test_reason_values_match_everywhere():
    values = {r.value for r in EarlyEndReason}
    assert values == set(END_REASON_LABELS)
    assert VEHICLE_FAULT in values and is_fault_end(VEHICLE_FAULT)
    for table, name in ((Booking.__table__, "ck_bookings_early_end_reason"),
                        (PartnerTrip.__table__, "ck_partner_trips_end_reason")):
        check = next(c for c in table.constraints if c.name == name)
        assert all(f"'{v}'" in str(check.sqltext) for v in values)


def _trip(**overrides) -> TripToRecord:
    base = dict(
        trip_id=5, tenant_id=1, partner_id=2, vehicle_id=3, plate="KDA 123A",
        started_at=START, ended_at=None, rate=Decimal("2500"), end_reason=None,
    )
    base.update(overrides)
    return TripToRecord(**base)


def test_recorder_takes_only_finished_unrecorded_days():
    now = START + timedelta(hours=53)  # days 1-2 finished, day 3 running
    assert [b.index for b in days_to_record(_trip(), set(), now)] == [1, 2]
    assert [b.index for b in days_to_record(_trip(), {1}, now)] == [2]
    assert days_to_record(_trip(), {1, 2}, now) == []


def test_recorder_applies_the_fault_rule():
    ended = _trip(ended_at=START + timedelta(hours=48 + 5), end_reason=VEHICLE_FAULT)
    assert [b.index for b in days_to_record(ended, set(), LATER)] == [1, 2]


def test_ledger_rows_describe_car_and_day_only():
    rows = ledger_rows(_trip(), days_to_record(_trip(), set(), START + timedelta(hours=30)))
    assert len(rows) == 1
    row = rows[0]
    assert row["description"] == "Day 1 of trip · KDA 123A"
    assert row["amount"] == Decimal("2500") and row["day_index"] == 1
    assert row["period_date"] == START.date()
    assert describe_day(4, None) == "Day 4 of trip"


def test_end_early_payload_needs_a_note_for_other():
    from pydantic import ValidationError

    from app.schemas.booking import EndTripEarlyPayload

    with pytest.raises(ValidationError):
        EndTripEarlyPayload(reason="other")
    with pytest.raises(ValidationError):
        EndTripEarlyPayload(reason="other", note="   ")
    assert EndTripEarlyPayload(reason="other", note=" Client emergency ").note == "Client emergency"
    assert EndTripEarlyPayload(reason="vehicle_fault").note is None
