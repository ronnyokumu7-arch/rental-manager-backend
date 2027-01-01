"""The single entry point from the core booking system into the partner module.

Core code calls ``sync_trip(db, booking)`` after every trip transition (start,
complete, cancel, end early, extend, destination change), inside the same
transaction. It is a no-op for cars that have no partner.

A partner trip is created only by the start transition (``starting=True``).
A car assigned to a partner while it is already out on a rental earns from
its next trip, never from the middle of one.

Writes go through RLS as the calling session: an agency user or a system job.
Sessions without a logged-in agency user (client portal, public links) are
refused by the database, so they can never create or alter partner trips.
"""
from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ConflictError
from app.models.bookings import Booking, BookingStatus
from app.partners.earnings import DAILY_RATE_TYPE, PLATFORM_TZ
from app.partners.models import (
    PartnerAgreement,
    PartnerAgreementStatus,
    PartnerLedgerEntry,
    PartnerTrip,
    PartnerTripStatus,
    PartnerVehicleAssignment,
)

_TRACKED = (BookingStatus.active, BookingStatus.completed, BookingStatus.cancelled)


def _now() -> datetime:
    return datetime.now(timezone.utc)


async def undo_trip(db: AsyncSession, booking: Booking) -> None:
    """The start was a mistake. The trip is closed with no length, so it earns
    nothing, and let go of the booking: starting it again makes a new one.
    (Agency sessions may not delete partner trips.) Flushes, never commits."""
    trip = (
        await db.execute(
            select(PartnerTrip)
            .where(PartnerTrip.tenant_id == booking.tenant_id, PartnerTrip.booking_id == booking.id)
            .with_for_update()
        )
    ).scalars().first()
    if trip is None:
        return
    paid_day = (
        await db.execute(select(PartnerLedgerEntry.id).where(PartnerLedgerEntry.trip_id == trip.id).limit(1))
    ).first()
    if paid_day is not None:
        raise ConflictError(
            title="Too Late to Undo",
            message="The car's partner has already earned a day from this trip. Use End trip early and choose a reason instead.",
        )
    trip.status = PartnerTripStatus.cancelled
    trip.ended_at = trip.started_at
    trip.booking_id = None
    await db.flush()


async def sync_trip(db: AsyncSession, booking: Booking, *, starting: bool = False) -> Optional[PartnerTrip]:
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
        # A trip exists only once it has actually started, and only the start
        # transition creates it. Bookings cancelled before starting never earn.
        if not starting or booking.status != BookingStatus.active:
            return None
        # The car's open partner assignment decides who earns and at what rate, but
        # only inside a signed, running partnership: a car waiting for its contract,
        # or a partnership that hasn't reached its start date, earns nothing.
        now = _now()
        assignment = (
            await db.execute(
                select(
                    PartnerVehicleAssignment.partner_id,
                    PartnerVehicleAssignment.daily_rate,
                    PartnerVehicleAssignment.rate_type,
                )
                .join(PartnerAgreement, PartnerAgreement.id == PartnerVehicleAssignment.agreement_id)
                .where(
                    PartnerVehicleAssignment.vehicle_id == booking.vehicle_id,
                    PartnerVehicleAssignment.tenant_id == booking.tenant_id,
                    PartnerVehicleAssignment.unassigned_at.is_(None),
                    PartnerAgreement.tenant_id == booking.tenant_id,
                    PartnerAgreement.status == PartnerAgreementStatus.active,
                    PartnerAgreement.starts_on <= now.astimezone(PLATFORM_TZ).date(),
                    # Past the lease's last day the car no longer earns, even before the job ends it.
                    or_(
                        PartnerAgreement.lease_ends_on.is_(None),
                        PartnerAgreement.lease_ends_on >= now.astimezone(PLATFORM_TZ).date(),
                    ),
                )
            )
        ).first()
        if assignment is None:
            return None
        trip = PartnerTrip(
            tenant_id=booking.tenant_id,
            partner_id=assignment.partner_id,
            vehicle_id=booking.vehicle_id,
            booking_id=booking.id,
            status=PartnerTripStatus.active,
            started_at=now,
            # Frozen at the start: later rate changes never touch running trips.
            # A monthly-rate car's trip earns nothing itself; its days are paid instead.
            rate=assignment.daily_rate,
            rate_type=assignment.rate_type or DAILY_RATE_TYPE,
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
        if booking.status in (BookingStatus.completed, BookingStatus.cancelled):
            # Why the agency ended it early, if it did (vehicle_fault changes the last day).
            trip.end_reason = booking.early_end_reason
        if booking.status == BookingStatus.completed:
            trip.status = PartnerTripStatus.completed
            trip.ended_at = max(booking.actual_return_at or _now(), trip.started_at)
        elif booking.status == BookingStatus.cancelled:
            trip.status = PartnerTripStatus.cancelled
            trip.ended_at = max(booking.cancelled_at or _now(), trip.started_at)

    await db.flush()
    return trip
