# app/jobs/booking_jobs.py
import logging
import uuid
from datetime import datetime, timezone, timedelta

from sqlalchemy import exists, func, select
from sqlalchemy.orm import selectinload

from app.core.redis_client import get_redis
from app.db.database import AsyncSessionLocal, set_system_rls_context
from app.models.bookings import Booking, BookingStatus
from app.models.invoices import Invoice, InvoiceStatus
from app.models.activity_log import ActivityLog
from app.models.users import User, UserRole
from app.services.activity_log import ActivityLogService
from app.services.booking_money import refunds_owed
from app.services.notification_triggers import NotificationTriggers

logger = logging.getLogger(__name__)

ARCHIVE_AFTER_DAYS = 30
REMIND_AFTER = timedelta(minutes=30)  # past the return or pickup time
PICKUP_REMINDER_WINDOW = timedelta(days=1)  # older pickups show in Needs Attention only


async def run_booking_auto_archive():
    """
    Auto-archives old bookings (completed or cancelled, including no-shows).
    Bookings with money still owed, by the client or back to them, stay where staff see them.
    Uses a Redis distributed lock to prevent duplicate execution across multiple workers/pods.
    Fail-soft: if Redis is unavailable, the job skips with a warning (does not crash).

    ✅ No-show bookings are archived automatically — they have status=cancelled
    with cancellation_reason="no_show", so they're captured by the cancelled filter.
    """
    redis_client = await get_redis()
    if redis_client is None:
        logger.warning(
            "⚠️ Redis unavailable — skipping booking auto-archive to prevent duplicate runs. "
            "Job will retry on next scheduled execution."
        )
        return

    lock_name = "lock:booking_auto_archive"
    lock_token = uuid.uuid4().hex
    lock_timeout = 3600

    try:
        acquired = await redis_client.set(lock_name, lock_token, nx=True, ex=lock_timeout)
    except Exception as exc:
        logger.error("Failed to acquire booking archive lock: %s", exc)
        return

    if not acquired:
        logger.info("Booking auto-archive job is already running on another instance. Skipping.")
        return

    logger.info("Starting booking auto-archive job...")

    count = 0
    try:
        async with AsyncSessionLocal() as db:
            try:
                await set_system_rls_context(db)
                now = datetime.now(timezone.utc)
                cutoff = now - timedelta(days=ARCHIVE_AFTER_DAYS)

                # ✅ Only terminal statuses — no-shows are status=cancelled
                # with cancellation_reason="no_show", so they're included here.
                archivable_statuses = [
                    BookingStatus.completed,
                    BookingStatus.cancelled,
                ]

                stmt = select(Booking).where(
                    Booking.status.in_(archivable_statuses),
                    Booking.is_archived == False,
                    Booking.updated_at <= cutoff,
                    ~exists().where(
                        Invoice.booking_id == Booking.id,
                        Invoice.doc_type == "invoice",
                        Invoice.status != InvoiceStatus.void,
                        Invoice.amount_due > func.coalesce(Invoice.amount_paid, 0),
                    ),
                )
                result = await db.execute(stmt)
                bookings = result.scalars().all()
                owed_back = {
                    refund.booking_id
                    for tenant_id in {b.tenant_id for b in bookings}
                    for refund in await refunds_owed(db, tenant_id)
                }
                bookings = [b for b in bookings if b.id not in owed_back]

                if not bookings:
                    logger.info("No bookings found to archive.")
                    return

                for booking in bookings:
                    booking.is_archived = True
                    booking.archived_at = now
                    count += 1

                await db.commit()
                logger.info(f"Successfully auto-archived {count} bookings.")

            except Exception as e:
                await db.rollback()
                logger.error(f"Booking auto-archive job failed: {e}", exc_info=True)

    finally:
        try:
            current_token = await redis_client.get(lock_name)
            if current_token == lock_token:
                await redis_client.delete(lock_name)
                logger.debug("Booking archive lock released.")
            else:
                logger.warning(
                    "Lock token mismatch on release — lock may have expired or been stolen. "
                    f"Expected: {lock_token[:8]}..., Got: {current_token[:8] if current_token else 'None'}..."
                )
        except Exception:
            logger.warning("Could not release booking archive lock", exc_info=True)


async def _remind_once(db, booking: Booking, *, action: str, label: str, about: datetime, notify) -> bool:
    """Tell the agency's staff, once per booking and time (new dates can remind again).
    The history entry is what remembers it, so clearing notifications doesn't repeat it."""
    about_key = about.isoformat()
    done = (await db.execute(select(ActivityLog.id).where(
        ActivityLog.tenant_id == booking.tenant_id,
        ActivityLog.target_type == "booking",
        ActivityLog.target_id == booking.id,
        ActivityLog.action == action,
        ActivityLog.details["about"].as_string() == about_key,
    ).limit(1))).first()
    if done:
        return False
    client, vehicle = booking.client, booking.vehicle
    await ActivityLogService.log(
        db=db, tenant_id=booking.tenant_id, user_id=None, action=action, label=label,
        target_type="booking", target_id=booking.id,
        summary={
            "booking_number": booking.booking_number,
            "client_name": client.full_name if client else None,
            "client_phone": client.phone if client else None,
            "vehicle": f"{vehicle.make} {vehicle.model}" if vehicle else None,
            "plate_number": vehicle.plate_number if vehicle else None,
        },
        details={"about": about_key}, priority=4,
    )
    staff = (await db.execute(select(User.id).where(
        User.tenant_id == booking.tenant_id, User.is_active == True, User.is_suspended == False,  # noqa: E712
        User.role.in_([UserRole.tenant_admin, UserRole.tenant_staff]),
    ))).scalars().all()
    if staff:
        await notify(
            db=db, tenant_id=booking.tenant_id, user_ids=list(staff), booking_id=booking.id,
            booking_number=booking.booking_number or f"#{booking.id}",
            client_name=client.full_name if client else "The client",
            car=vehicle.plate_number if vehicle else "the car",
        )
    return True


async def run_trip_reminders():
    """Tells staff about a car that isn't back and a pickup that hasn't started.

    Nothing is started or ended here: only staff know whether the client has the
    car. A late trip keeps running until someone returns the car or extends it."""
    redis_client = await get_redis()
    if redis_client is None:
        logger.warning("⚠️ Redis unavailable — skipping trip reminders this time.")
        return
    lock_name, lock_token = "lock:trip_reminders", uuid.uuid4().hex
    try:
        acquired = await redis_client.set(lock_name, lock_token, nx=True, ex=600)
    except Exception as exc:
        logger.error("Failed to acquire trip reminders lock: %s", exc)
        return
    if not acquired:
        return

    try:
        async with AsyncSessionLocal() as db:
            await set_system_rls_context(db)
            now = datetime.now(timezone.utc)
            due_back = func.coalesce(Booking.scheduled_return_at, Booking.end_date)
            pickup = func.coalesce(Booking.pickup_at, Booking.start_date)
            people = (selectinload(Booking.client), selectinload(Booking.vehicle))
            late = (await db.execute(select(Booking).options(*people).where(
                Booking.status == BookingStatus.active, Booking.is_archived == False,  # noqa: E712
                due_back <= now - REMIND_AFTER,
            ))).scalars().all()
            waiting = (await db.execute(select(Booking).options(*people).where(
                Booking.status == BookingStatus.confirmed, Booking.is_archived == False,  # noqa: E712
                pickup <= now - REMIND_AFTER, pickup > now - PICKUP_REMINDER_WINDOW,
            ))).scalars().all()

            jobs = [(b, "trip_overdue", "Car Not Back", b.scheduled_return_at or b.end_date,
                     NotificationTriggers.on_car_late) for b in late]
            jobs += [(b, "pickup_not_started", "Pickup Not Started", b.pickup_at or b.start_date,
                      NotificationTriggers.on_pickup_not_started) for b in waiting]
            sent = 0
            for booking, action, label, about, notify in jobs:
                booking_id = booking.id
                try:
                    async with db.begin_nested():
                        sent += await _remind_once(db, booking, action=action, label=label, about=about, notify=notify)
                except Exception as exc:
                    logger.error(f"❌ Trip reminder failed for booking {booking_id}: {exc}", exc_info=True)
            await db.commit()
            if sent:
                logger.info(f"Sent {sent} trip reminder(s).")
    except Exception as exc:
        logger.error(f"Trip reminders job failed: {exc}", exc_info=True)
    finally:
        try:
            if await redis_client.get(lock_name) == lock_token:
                await redis_client.delete(lock_name)
        except Exception:
            logger.warning("Could not release trip reminders lock", exc_info=True)


async def run_unconfirmed_expiry():
    """Unconfirmed bookings past their original end date cancel themselves as expired
    (user decision 2027-01-01). No fee; anything the client paid shows as owed back and
    the agency decides. One with a payment report still waiting is left for staff."""
    from app.services.cache import invalidate_booking_cache, invalidate_invoice_cache

    redis_client = await get_redis()
    if redis_client is None:
        logger.warning("⚠️ Redis unavailable — skipping unconfirmed booking expiry this time.")
        return
    lock_name, lock_token = "lock:unconfirmed_expiry", uuid.uuid4().hex
    try:
        acquired = await redis_client.set(lock_name, lock_token, nx=True, ex=1800)
    except Exception as exc:
        logger.error("Failed to acquire unconfirmed expiry lock: %s", exc)
        return
    if not acquired:
        return

    try:
        async with AsyncSessionLocal() as db:
            await set_system_rls_context(db)
            expired, tenants = await expire_unconfirmed(db)
            for tenant_id in tenants:
                await invalidate_booking_cache(tenant_id)
                await invalidate_invoice_cache(tenant_id)
            if expired:
                logger.info(f"Cancelled {expired} unconfirmed booking(s) past their end date.")
    except Exception as exc:
        logger.error(f"Unconfirmed booking expiry failed: {exc}", exc_info=True)
    finally:
        try:
            if await redis_client.get(lock_name) == lock_token:
                await redis_client.delete(lock_name)
        except Exception:
            logger.warning("Could not release unconfirmed expiry lock", exc_info=True)


async def expire_unconfirmed(db, now: datetime | None = None) -> tuple[int, set[int]]:
    """The work of run_unconfirmed_expiry, one booking at a time (one failure stops no other).
    Returns how many were cancelled and their agencies."""
    from app.services.booking_lifecycle import BookingLifecycleService

    now = now or datetime.now(timezone.utc)
    ends = func.coalesce(Booking.scheduled_return_at, Booking.end_date)
    ids = (await db.execute(select(Booking.id).where(
        Booking.status == BookingStatus.pending, Booking.is_archived == False,  # noqa: E712
        ends <= now,
    ).order_by(Booking.id))).scalars().all()
    done, tenants = 0, set()
    for booking_id in ids:
        try:
            async with db.begin_nested():
                booking = (await db.execute(
                    select(Booking).where(Booking.id == booking_id).with_for_update()
                )).scalars().first()
                if booking and await BookingLifecycleService.expire_unconfirmed(db, booking):
                    done += 1
                    tenants.add(booking.tenant_id)
        except Exception as exc:
            logger.error(f"❌ Couldn't expire unconfirmed booking {booking_id}: {exc}", exc_info=True)
    await db.commit()
    return done, tenants
