from datetime import date, datetime, timezone

import pytest
from pydantic import ValidationError

from app.models.bookings import BookingStatus
from app.schemas.investor_ledger import InvestorLedgerTransactionCreate
from app.services.investor_ledger import daily_periods, monthly_periods


def test_daily_periods_accrue_completed_days_for_active_bookings_only():
    periods = daily_periods(
        start_at=datetime(2026, 12, 1, 10, tzinfo=timezone.utc),
        scheduled_end_at=datetime(2026, 12, 5, 10, tzinfo=timezone.utc),
        billable_days=4,
        actual_return_at=None,
        status=BookingStatus.active,
        through=date(2026, 12, 3),
    )

    assert periods == [date(2026, 12, 1), date(2026, 12, 2), date(2026, 12, 3)]
    assert daily_periods(
        start_at=datetime(2026, 12, 1, 10, tzinfo=timezone.utc),
        scheduled_end_at=datetime(2026, 12, 5, 10, tzinfo=timezone.utc),
        billable_days=4,
        actual_return_at=None,
        status=BookingStatus.confirmed,
        through=date(2026, 12, 3),
    ) == []


def test_completed_booking_accrual_respects_early_actual_return():
    periods = daily_periods(
        start_at=datetime(2026, 12, 1, 10, tzinfo=timezone.utc),
        scheduled_end_at=datetime(2026, 12, 5, 10, tzinfo=timezone.utc),
        billable_days=4,
        actual_return_at=datetime(2026, 12, 2, 10, tzinfo=timezone.utc),
        status=BookingStatus.completed,
        through=date(2026, 12, 5),
    )

    assert periods == [date(2026, 12, 1)]


def test_monthly_periods_handle_month_end_and_accrue_only_completed_cycles():
    start = date(2026, 1, 31)
    end = date(2026, 3, 31)

    assert monthly_periods(start, end, 2, None, date(2026, 2, 27)) == []
    assert monthly_periods(start, end, 2, None, date(2026, 2, 28)) == [date(2026, 1, 31)]
    assert monthly_periods(start, end, 2, None, date(2026, 3, 31)) == [
        date(2026, 1, 31),
        date(2026, 2, 28),
    ]


def test_ledger_transaction_description_is_trimmed_and_cannot_be_blank():
    payload = InvestorLedgerTransactionCreate(amount="100.00", description="  Service fee  ")
    assert payload.description == "Service fee"

    with pytest.raises(ValidationError):
        InvestorLedgerTransactionCreate(amount="100.00", description="   ")
    with pytest.raises(ValidationError):
        InvestorLedgerTransactionCreate(amount="100.00", description=None)
