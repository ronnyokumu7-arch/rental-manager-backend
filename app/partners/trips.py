"""The single entry point from the core booking system into the partner module.

Core code calls ``sync_trip(db, booking)`` after every trip transition (start,
complete, cancel, extend, destination change), inside the same transaction.
It is a no-op for cars that have no partner.

Writes go through RLS as the calling session: an agency user or a system job.
Sessions without a logged-in agency user (client portal, public links) are
refused by the database, so they can never create or alter partner trips.
"""
from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ConflictError
from app.models.bookings import Booking, BookingStatus
from app.models.vehicles import Vehicle
from app.partners.models import PartnerTrip, PartnerTripStatus

_TRACKED = (BookingStatus.active, BookingStatus.completed, BookingStatus.cancelled)


def _now() -> datetime:
    return datetime.now(timezone.utc)


async def sync_trip(db: AsyncSession, booking: Booking) -> Optional[PartnerTrip]:
    """Create or update the partner trip for ``booking``. Flushes, never commits."""
    if booking.status not in _TRACKED:
        return None

    trip = (
        await db.execute(
            select(PartnerTrip)
            .where(
                PartnerTrip.tenant_id == booking.tenant_id,
                PartnerTrip.booking_id == booking.id,
            )
            .with_for_update()
        )
    ).scalars().first()

    if trip is None:
        # A trip exists only once it has actually started. Bookings cancelled
        # before starting never earn and are never copied here.
        if booking.status != BookingStatus.active:
            return None
        vehicle = (
            await db.execute(
                select(
                    Vehicle.id,
                    Vehicle.partner_id,
                    Vehicle.investor_lease_rate,
                    Vehicle.lease_rate_type,
                ).where(
                    Vehicle.id == booking.vehicle_id,
                    Vehicle.tenant_id == booking.tenant_id,
                )
            )
        ).first()
        if vehicle is None or vehicle.partner_id is None:
            return None
        trip = PartnerTrip(
            tenant_id=booking.tenant_id,
            partner_id=vehicle.partner_id,
            vehicle_id=vehicle.id,
            booking_id=booking.id,
            status=PartnerTripStatus.active,
            started_at=_now(),
            # The rate the booking froze when it was created wins; otherwise the
            # car's current partner rate.
            rate=(
                booking.investor_lease_rate
                if booking.investor_lease_rate is not None
                else vehicle.investor_lease_rate
            ),
            rate_type=booking.investor_lease_rate_type or vehicle.lease_rate_type,
        )
        db.add(trip)
    elif trip.vehicle_id != booking.vehicle_id:
        # Core blocks this with a friendly error; this is the last line of defence
        # so one partner's earnings can never move to another partner's car.
        raise ConflictError(
            title="Vehicle Locked To Trip",
            message="This trip has started, so its vehicle can't be changed. End the trip and start a new booking instead.",
        )

    trip.scheduled_return_at = booking.scheduled_return_at or booking.end_date
    trip.destination = booking.destination

    if trip.ended_at is None:
        if booking.status == BookingStatus.completed:
            trip.status = PartnerTripStatus.completed
            trip.ended_at = max(booking.actual_return_at or _now(), trip.started_at)
        elif booking.status == BookingStatus.cancelled:
            trip.status = PartnerTripStatus.cancelled
            trip.ended_at = max(booking.cancelled_at or _now(), trip.started_at)

    await db.flush()
    return trip
