from datetime import date, datetime, timezone
from decimal import Decimal

import pytest
from pydantic import ValidationError

from app.models.bookings import Booking, BookingStatus
from app.models.airport_transfer import AirportTransfer as _AirportTransfer
from app.models.vehicles import Vehicle
from app.schemas.investor_ledger import InvestorLedgerTransactionCreate
from app.schemas.vehicle import InvestorVehicleAgencyUpdate
from app.services.booking_factory import _price
from app.services.investor_ledger import (
    daily_booking_rate,
    daily_periods,
    monthly_contract_anchor_date,
    monthly_periods,
    next_monthly_earning_date,
)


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
    anchor = date(2026, 1, 31)

    assert monthly_periods(anchor, 2, date(2026, 2, 27)) == []
    assert monthly_periods(anchor, 2, date(2026, 2, 28)) == [date(2026, 1, 31)]
    assert monthly_periods(anchor, 2, date(2026, 3, 31)) == [
        anchor,
        date(2026, 2, 28),
    ]


def test_monthly_contract_anchor_uses_later_signature_in_nairobi_time():
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    investor_signed = datetime(2026, 1, 31, 20, 30, tzinfo=timezone.utc)
    agency_signed = datetime(2026, 1, 31, 21, 30, tzinfo=timezone.utc)

    assert monthly_contract_anchor_date(start, investor_signed, agency_signed) == date(2026, 2, 1)
    assert monthly_contract_anchor_date(start, None, None) == date(2026, 1, 1)


def test_next_monthly_earning_date_includes_due_today_and_stops_at_term_end():
    anchor = date(2026, 1, 31)

    assert next_monthly_earning_date(anchor, 2, date(2026, 2, 28)) == date(2026, 2, 28)
    assert next_monthly_earning_date(anchor, 2, date(2026, 3, 1)) == date(2026, 3, 31)
    assert next_monthly_earning_date(anchor, 2, date(2026, 4, 1)) is None


def test_ledger_transaction_description_is_trimmed_and_cannot_be_blank():
    payload = InvestorLedgerTransactionCreate(amount="100.00", description="  Service fee  ")
    assert payload.description == "Service fee"

    with pytest.raises(ValidationError):
        InvestorLedgerTransactionCreate(amount="100.00", description="   ")
    with pytest.raises(ValidationError):
        InvestorLedgerTransactionCreate(amount="100.00", description=None)


def test_daily_booking_rate_uses_the_rate_snapshot_and_skips_non_daily_bookings():
    vehicle = Vehicle(
        owner_id=9,
        investor_lease_rate=Decimal("3000.00"),
        lease_rate_type="daily",
    )
    booking = Booking(
        vehicle=vehicle,
        daily_rate=Decimal("3500.00"),
        investor_lease_rate=Decimal("2500.00"),
        investor_lease_rate_type="daily",
    )

    assert booking.daily_rate == Decimal("3500.00")
    assert daily_booking_rate(booking) == Decimal("2500.00")

    booking.investor_lease_rate_type = "monthly"
    assert daily_booking_rate(booking) is None


def test_client_booking_price_uses_agency_rate_not_investor_lease_rate():
    vehicle = Vehicle(
        daily_rate=Decimal("3500.00"),
        investor_lease_rate=Decimal("2500.00"),
    )
    result = _price(
        service_type="selfdrive",
        vehicle=vehicle,
        driver=None,
        pickup=datetime(2026, 12, 10, 9, tzinfo=timezone.utc),
        ret=datetime(2026, 12, 12, 9, tzinfo=timezone.utc),
        service_details=None,
        toll_fees=Decimal("0"),
        parking_fees=Decimal("0"),
    )

    assert result["daily_rate"] == Decimal("3500.00")
    assert result["computed_total"] == Decimal("7000.00")


def test_daily_booking_rate_does_not_backfill_bookings_without_a_snapshot():
    vehicle = Vehicle(owner_id=9, investor_lease_rate="1800.00", lease_rate_type="daily")
    booking = Booking(
        vehicle=vehicle,
        investor_lease_rate=None,
        investor_lease_rate_type=None,
    )

    assert daily_booking_rate(booking) is None


def test_investor_vehicle_agency_update_rejects_unknown_lease_frequency():
    with pytest.raises(ValidationError):
        InvestorVehicleAgencyUpdate(lease_rate_type="weekly")
    with pytest.raises(ValidationError):
        InvestorVehicleAgencyUpdate(make="Toyota")
