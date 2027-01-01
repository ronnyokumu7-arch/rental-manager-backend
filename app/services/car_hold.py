"""Which bookings hold their car (user decision 2027-01-01).

- A confirmed booking and a running trip always hold it.
- An unconfirmed (pending) booking holds it only until its pickup time. Once the
  pickup passes unconfirmed, the car is free for new bookings; the booking waits
  under "Unconfirmed" (a new car or dates can be given to it) until its original
  end date, when it cancels itself as expired (app/jobs/booking_jobs.py).

Used by the double-booking check (booking_factory._assert_vehicle_free) and the
agency website's availability search (app/website/service.py), so both agree.
"""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import and_, func, or_

from app.models.bookings import Booking, BookingStatus


def holds_car(now: datetime):
    """SQL condition: this booking keeps its car for its dates."""
    return or_(
        Booking.status.in_((BookingStatus.confirmed, BookingStatus.active)),
        and_(Booking.status == BookingStatus.pending,
             func.coalesce(Booking.pickup_at, Booking.start_date) > now),
    )


def unconfirmed_past_pickup(now: datetime):
    """SQL condition: an unconfirmed booking whose pickup has passed (it no longer holds its car)."""
    return and_(Booking.status == BookingStatus.pending,
                func.coalesce(Booking.pickup_at, Booking.start_date) <= now)
