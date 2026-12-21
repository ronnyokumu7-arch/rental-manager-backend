"""Partner-facing wording: car states and why a trip ended early."""
import pytest

from app.models.bookings import EarlyEndReason
from app.models.vehicles import VehicleStatus
from app.partners.portal import schemas
from app.partners.portal.wording import car_name, car_state, end_note


@pytest.mark.parametrize(
    "status,expected",
    [("available", "available"), ("rented", "on_trip"), ("maintenance", "in_service"),
     ("pending_activation", "not_ready"), ("retired", "retired")],
)
def test_fleet_status_reads_in_owner_words(status, expected):
    assert car_state(status, has_running_trip=False) == expected


def test_running_trip_wins_over_fleet_status():
    assert car_state("available", has_running_trip=True) == "on_trip"


def test_every_fleet_status_maps_to_a_portal_state():
    states = set(schemas.CarState.__args__)
    assert {car_state(s.value, False) for s in VehicleStatus} <= states


def test_every_early_end_reason_has_a_note_without_staff_detail():
    for reason in EarlyEndReason:
        note = end_note(reason.value)
        assert note and note.endswith(".")
    assert end_note(None) is None
    assert "12 hours" in end_note("vehicle_fault")


def test_car_name():
    assert car_name("Toyota", "Axio", 2018) == "2018 Toyota Axio"
    assert car_name(None, None, None) is None


def test_portal_shapes_never_carry_client_or_staff_fields():
    forbidden = {"client", "client_id", "booking_id", "booking_number", "price", "client_price",
                 "notes", "created_by", "total_amount"}
    for model in (schemas.PortalCarOut, schemas.PortalTripOut, schemas.PortalEntryOut,
                  schemas.PortalSummaryOut, schemas.PortalAgreementOut, schemas.PortalAgencyOut):
        assert not forbidden & set(model.model_fields), model.__name__


def test_account_numbers_are_cut_to_last_four():
    from app.partners.portal.wording import last4

    assert last4("0123 4567 8901") == "8901"
    assert last4("12") == "12"
    assert last4(None) is None and last4("   ") is None


def test_payout_details_never_carry_the_full_account_number():
    assert "bank_account_number" not in schemas.PortalPayoutDetailsOut.model_fields
