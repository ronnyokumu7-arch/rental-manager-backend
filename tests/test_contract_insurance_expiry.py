"""The car's insurance expiry is kept with the signature and shown as signed, but it
never reads as a change to a signed contract: a renewal mid-trip doesn't ask the
client to sign again, and contracts signed before it was kept have none (2026-12-31)."""
from datetime import datetime, timezone
from types import SimpleNamespace

from app.services import contract_price as cp


def _snap(expiry=None, keep=True):
    vehicle = SimpleNamespace(id=1, make="Toyota", model="Axio", year=2017, plate_number="KDN 670B", vin=None,
                              insurance_number="A14463991", current_mileage=270994, insurance_expiry=expiry)
    booking = SimpleNamespace(booking_number="B1", pickup_location="Utawala", return_location="Utawala",
                              destination="Nairobi", pickup_at=None, scheduled_return_at=None,
                              start_date=datetime(2027, 1, 2, tzinfo=timezone.utc),
                              end_date=datetime(2027, 1, 5, tzinfo=timezone.utc), billable_days=3, daily_rate=4000)
    snap = cp.build(booking, None, vehicle, None, {"currency": "KES", "total": "12000", "discount": "0"})
    if not keep:
        snap["vehicle"].pop("insurance_expiry")
    return snap


def test_the_expiry_is_kept_and_read_back_as_a_date():
    expiry = datetime(2027, 8, 17, tzinfo=timezone.utc)
    shown = cp.view(_snap(expiry))
    assert shown["vehicle"].insurance_expiry == expiry


def test_a_renewal_or_an_older_snapshot_is_not_a_change():
    signed = _snap(datetime(2027, 8, 17, tzinfo=timezone.utc))
    assert cp.same(signed, _snap(datetime(2028, 8, 17, tzinfo=timezone.utc)))  # renewed mid-trip
    older = _snap(keep=False)  # signed before the expiry was kept
    assert cp.same(older, _snap(datetime(2027, 8, 17, tzinfo=timezone.utc)))
    assert cp.view(older)["vehicle"].insurance_expiry is None
