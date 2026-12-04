# app/services/booking_task_service.py

from datetime import datetime, timedelta
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.bookings import Booking
from app.models.task import TaskPriority
from app.services.task_core import TaskCoreService


class BookingTaskService:
    """Handles all task generation logic specific to the Booking lifecycle."""

    @staticmethod
    async def on_booking_created(
        db: AsyncSession, booking: Booking, client_name: str, vehicle_plate: str,
        *, historical: bool = False, ongoing: bool = False,
    ):
        """Create one follow-up task for a direct or backfilled booking."""
        tenant_id = booking.tenant_id
        booking_id = booking.id
        booking_ref = booking.booking_number or f"#{booking.id}"
        now = datetime.now()
        task_title = (
            f"Complete Records for Ongoing Booking {booking_ref}"
            if ongoing else f"Complete Records for Historical Booking {booking_ref}"
            if historical else f"Process Booking {booking_ref}: Generate Invoice & Contract"
        )
        next_steps = (
            "1. Generate and share the contract for client signing.\n"
            "2. Generate the invoice and reconcile any outstanding payment.\n"
            "3. Record the vehicle return and mileage when it comes back."
            if ongoing else
            "1. Generate and send the invoice and contract.\n"
            "2. Reconcile any outstanding payment and vehicle mileage."
            if historical else
            f"1. Generate and send the invoice and contract.\n"
            f"2. Ensure the vehicle is prepared and ready for dispatch on {booking.start_date.strftime('%Y-%m-%d')}."
        )

        await TaskCoreService.smart_create_task(
            db=db, 
            tenant_id=tenant_id, 
            target_role="Admin",
            title=task_title,
            description=(
                f"New booking created for {client_name} using {vehicle_plate}.\n\n"
                f"Next Steps:\n{next_steps}"
            ),
            category="operations", 
            priority=TaskPriority.high,
            due_date=now + timedelta(hours=24),
            target_type="booking", 
            target_id=booking_id
        )
