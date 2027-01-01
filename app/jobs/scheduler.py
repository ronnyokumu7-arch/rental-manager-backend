# app/jobs/scheduler.py
import logging
import os

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger
from apscheduler.executors.asyncio import AsyncIOExecutor
from apscheduler.events import EVENT_JOB_ERROR, EVENT_JOB_EXECUTED

# Setup logging for the scheduler process
logger = logging.getLogger(__name__)

# ✅ Configure the scheduler to use an AsyncIO executor
# This ensures that our 'async def' job functions are properly awaited
# in the background thread without blocking or crashing the event loop.
executors = {
    "default": AsyncIOExecutor()
}

# The application lifespan already owns an asyncio event loop. Using the
# asyncio scheduler ensures coroutine jobs are awaited on that loop.
scheduler = AsyncIOScheduler(timezone="UTC", executors=executors)


# ✅ Job lifecycle listeners — surface execution success/failure in logs
# so silent failures in background jobs no longer hide behind APScheduler defaults.
def _on_job_executed(event):
    logger.info(f"✅ Job completed: {event.job_id}")


def _on_job_error(event):
    logger.error(
        f"❌ Job FAILED: {event.job_id} — exception={event.exception!r}, traceback={event.traceback}",
    )


scheduler.add_listener(_on_job_executed, EVENT_JOB_EXECUTED)
scheduler.add_listener(_on_job_error, EVENT_JOB_ERROR)


def _register_job(job_func, trigger, job_id, name):
    """
    Register a single job independently. If the import or registration
    of one job fails, it does NOT prevent the other jobs from starting.
    """
    try:
        scheduler.add_job(
            job_func,
            trigger=trigger,
            id=job_id,
            name=name,
            replace_existing=True,
            max_instances=1,          # ✅ Prevents pile-up if a run overruns its interval
            misfire_grace_time=3600,  # Allow job to run if missed by up to 1 hour
        )
        logger.info(f"✅ Registered job: {name} ({job_id})")
        return True
    except Exception as e:
        logger.error(f"❌ Failed to register job '{name}' ({job_id}): {e}", exc_info=True)
        return False


def start_scheduler():
    """
    Starts the background scheduler.
    Only starts if ENABLE_SCHEDULER is set to 'true' in the environment.
    """
    # 1. Environment Guard: Prevent multi-pod execution conflicts
    # (Redis distributed locks inside the jobs themselves are a second layer of defense)
    enable_scheduler = os.getenv("ENABLE_SCHEDULER", "false").lower() == "true"

    if not enable_scheduler:
        # print, not logger.info: info messages don't reach Render's logs.
        print("⏸️ Scheduler is off (ENABLE_SCHEDULER is not true). No automatic jobs will run.", flush=True)
        return

    logger.info("Starting background scheduler with AsyncIO executor...")

    # 2. ✅ Independent imports — one broken module no longer blocks the others.
    #    Each is imported lazily and registered in isolation.
    jobs_to_register = []

    try:
        from app.jobs.subscription_jobs import run_subscription_lifecycle
        jobs_to_register.append((
            run_subscription_lifecycle,
            CronTrigger(hour=0, minute=0),
            "subscription_lifecycle",
            "Daily subscription lifecycle check",
        ))
    except Exception as e:
        logger.error(f"❌ Could not import subscription_jobs: {e}", exc_info=True)

    try:
        from app.jobs.quotation_jobs import expire_unaccepted_quotations
        jobs_to_register.append((
            expire_unaccepted_quotations,
            CronTrigger(hour=2, minute=0),
            "quotation_expiry",
            "Expire unaccepted quotations",
        ))
    except Exception as e:
        logger.error("Could not import quotation expiry job: %s", e, exc_info=True)

    try:
        from app.jobs.client_invite_jobs import purge_stale_invites
        jobs_to_register.append((
            purge_stale_invites,
            CronTrigger(hour=2, minute=15),
            "client_invite_purge",
            "Delete Invited clients 7 days after their link expired",
        ))
    except Exception as e:
        logger.error("Could not import client invite job: %s", e, exc_info=True)

    try:
        from app.jobs.booking_jobs import run_booking_auto_archive
        jobs_to_register.append((
            run_booking_auto_archive,
            CronTrigger(hour=1, minute=0),
            "booking_auto_archive",
            "Daily booking auto-archive",
        ))
    except Exception as e:
        logger.error(f"❌ Could not import booking_jobs: {e}", exc_info=True)

    try:
        from app.jobs.notification_jobs import run_notification_retention_cleanup
        jobs_to_register.append((
            run_notification_retention_cleanup,
            CronTrigger(hour=2, minute=30),
            "notification_retention_cleanup",
            "Notification retention cleanup",
        ))
    except Exception as e:
        logger.error(f"❌ Could not import notification_jobs: {e}", exc_info=True)

    try:
        from app.jobs.daily_commission import run_daily_commission_routine
        jobs_to_register.append((
            run_daily_commission_routine,
            CronTrigger(hour=21, minute=5),  # ✅ 00:05H EAT = 21:05H UTC
            "daily_commission",
            "Daily commission statements (00:05H EAT)",
        ))
    except Exception as e:
        logger.error(f"❌ Could not import daily_commission: {e}", exc_info=True)

    # ✅ UPKEEP: every 5 minutes, fixes car status drift and marks overdue invoices
    try:
        from app.services.daily_scheduler import DailySchedulerService
        jobs_to_register.append((
            DailySchedulerService.run_frequent_upkeep,
            IntervalTrigger(minutes=5),
            "frequent_upkeep",
            "Car status and overdue invoices (every 5 min)",
        ))
    except Exception as e:
        logger.error(f"❌ Could not import DailySchedulerService: {e}", exc_info=True)

    # ✅ TRIP REMINDERS: every 10 minutes, tells staff once about a car that isn't back
    # and a pickup that hasn't started. Trips only start and end when staff say so.
    try:
        from app.jobs.booking_jobs import run_trip_reminders
        jobs_to_register.append((
            run_trip_reminders,
            IntervalTrigger(minutes=10),
            "trip_reminders",
            "Late car and missed pickup reminders (every 10 min)",
        ))
    except Exception as e:
        logger.error(f"❌ Could not import run_trip_reminders: {e}", exc_info=True)

    # Unconfirmed bookings past their original end date cancel themselves as expired (user
    # decision 2027-01-01). No fee; money paid shows as owed back; the agency decides.
    try:
        from app.jobs.booking_jobs import run_unconfirmed_expiry
        jobs_to_register.append((
            run_unconfirmed_expiry,
            CronTrigger(minute=20),
            "unconfirmed_expiry",
            "Cancel unconfirmed bookings past their end date (hourly)",
        ))
    except Exception as e:
        logger.error(f"❌ Could not import run_unconfirmed_expiry: {e}", exc_info=True)

    # ✅ PARTNER EARNINGS: hourly, records each finished 24-hour earning day.
    # Idempotent (one row per trip day); statements show unrecorded days live.
    try:
        from app.partners.jobs import run_record_partner_earnings
        jobs_to_register.append((
            run_record_partner_earnings,
            IntervalTrigger(hours=1),
            "partner_earnings",
            "Record finished partner earning days (hourly)",
        ))
    except Exception as e:
        logger.error(f"❌ Could not import run_record_partner_earnings: {e}", exc_info=True)

    # ✅ PARTNER LEASES: hourly, reminds both sides 30 and 7 days before a lease's
    # last day and ends partnerships whose lease is over (never mid-trip).
    try:
        from app.partners.leases import run_partner_leases
        jobs_to_register.append((
            run_partner_leases,
            IntervalTrigger(hours=1),
            "partner_leases",
            "Partner lease reminders and endings (hourly)",
        ))
    except Exception as e:
        logger.error(f"❌ Could not import run_partner_leases: {e}", exc_info=True)

    # 3. Register each job independently
    for func, trigger, job_id, name in jobs_to_register:
        _register_job(func, trigger, job_id, name)

    # 4. Start the scheduler (only if at least one job registered successfully)
    if not jobs_to_register:
        logger.warning("⚠️ No jobs registered — scheduler will not start.")
        return

    try:
        scheduler.start()
        print(f"✅ Scheduler started with {len(scheduler.get_jobs())} job(s).", flush=True)
    except Exception as e:
        logger.error(f"❌ Failed to start scheduler: {e}", exc_info=True)


def stop_scheduler():
    """
    Safely shuts down the scheduler only if it is currently running.
    """
    if scheduler.running:
        logger.info("Shutting down scheduler...")
        scheduler.shutdown(wait=True)  # ✅ wait=True ensures running jobs finish gracefully
    else:
        logger.info("Scheduler was not running. Skipping shutdown.")
