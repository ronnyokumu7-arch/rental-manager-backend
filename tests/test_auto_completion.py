from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from app.models.bookings import BookingStatus
from app.models.vehicles import VehicleStatus
from app.services import booking_lifecycle
from app.services.booking_lifecycle import BookingLifecycleService
from app.services.notification import NotificationService
from app.services.notification_triggers import NotificationTriggers

AGREED = datetime.now(timezone.utc) - timedelta(hours=2, minutes=5)


class FlushOnlySession:
    async def flush(self):
        return None


@pytest.mark.asyncio
async def test_auto_completion_releases_vehicle_and_notifies(monkeypatch):
    booking = SimpleNamespace(
        id=42,
        tenant_id=7,
        vehicle_id=9,
        booking_number="BK-42",
        status=BookingStatus.active,
        actual_return_at=None,
        scheduled_return_at=AGREED,
        end_date=AGREED,
    )
    vehicle = SimpleNamespace(status=VehicleStatus.rented, mileage_due=False)
    notified = []
    synced = []

    async def sync_trip(_db, synced_booking, **kwargs):
        synced.append((synced_booking.id, synced_booking.status, kwargs))

    async def load_vehicle(*_args, **_kwargs):
        return vehicle

    async def notify(*_args, **_kwargs):
        notified.append(booking.id)

    monkeypatch.setattr(
        BookingLifecycleService,
        "_load_vehicle_locked",
        staticmethod(load_vehicle),
    )
    monkeypatch.setattr(BookingLifecycleService, "_notify_auto_completed", notify)
    monkeypatch.setattr(booking_lifecycle, "sync_trip", sync_trip)
    monkeypatch.setattr(
        BookingLifecycleService,
        "_invalidate",
        staticmethod(lambda *_args, **_kwargs: None),
    )

    result = await BookingLifecycleService.end_trip_auto(FlushOnlySession(), booking)

    assert result is booking
    assert booking.status == BookingStatus.completed
    # The agreed return time, not "now": 2 hours late would be an extra partner day.
    assert booking.actual_return_at == AGREED
    assert vehicle.status == VehicleStatus.available
    assert vehicle.mileage_due is True
    assert notified == [42]
    # The partner trip (if the car has a partner) ends in the same transaction.
    assert synced == [(42, BookingStatus.completed, {})]


@pytest.mark.asyncio
async def test_auto_completion_notification_identifies_system_completion(monkeypatch):
    captured = {}

    async def create(**kwargs):
        captured.update(kwargs)

    monkeypatch.setattr(NotificationService, "create", create)

    await NotificationTriggers.on_booking_completed(
        db=SimpleNamespace(),
        tenant_id=7,
        target_user_id=3,
        booking_number="BK-42",
        client_name="Jane Doe",
        booking_id=42,
        automated=True,
    )

    assert captured["title"] == "Trip ended automatically"
    assert captured["payload"]["automated_completion"] is True
