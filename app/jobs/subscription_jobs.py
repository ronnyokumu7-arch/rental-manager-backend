# app/jobs/subscription_jobs.py
import logging
import uuid
from datetime import datetime, timezone, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.config import get_settings
from app.core.redis_client import get_redis
from app.db.database import AsyncSessionLocal, set_system_rls_context
from app.models.subscriptions import Subscription, SubscriptionStatus, PlanType, BillingCycle
from app.models.tenants import Tenant
from app.services.cache import invalidate_subscription_cache
from app.services.email import (
    send_trial_ending_warning,
    send_subscription_past_due,
    send_subscription_suspended,
)

logger = logging.getLogger(__name__)

#: Days before a trial ends that the owner gets a reminder.
_TRIAL_WARNING_DAYS = (7, 3, 1)


async def run_subscription_lifecycle():
    """
    Daily subscription lifecycle check.
    Uses a Redis distributed lock to prevent duplicate execution across multiple workers/pods.
    Fail-soft: if Redis is unavailable, the job skips with a warning (does not crash).
    """
    # Everyone is free until FREE_UNTIL: no trial emails, nobody moved on or locked out.
    from app.core.free_period import FREE_UNTIL, billing_paused
    if billing_paused():
        logger.info("Subscription lifecycle paused: everyone is free until %s.", FREE_UNTIL.date())
        return

    # This job can lock agencies out, and the free tenant must never be. Without the
    # setting that says which agency that is, don't run at all.
    if get_settings().free_tenant_id is None:
        logger.error("FREE_TENANT_ID is not set: skipping the subscription lifecycle job.")
        return

    # ✅ Get Redis client from centralized module (returns None if unavailable)
    redis_client = await get_redis()
    if redis_client is None:
        logger.warning(
            "⚠️ Redis unavailable — skipping subscription lifecycle job to prevent duplicate runs. "
            "Job will retry on next scheduled execution."
        )
        return

    lock_name = "lock:subscription_lifecycle"
    lock_token = uuid.uuid4().hex
    lock_timeout = 3600  # 1 hour TTL (prevents deadlocks if job crashes)

    # 1. Attempt to acquire distributed lock
    try:
        acquired = await redis_client.set(lock_name, lock_token, nx=True, ex=lock_timeout)
    except Exception as e:
        logger.error(f"Failed to acquire subscription lifecycle lock: {e}")
        return

    if not acquired:
        logger.info("Subscription lifecycle job is already running on another instance. Skipping.")
        return

    logger.info("Running subscription lifecycle job...")

    # 2. Use async context manager for safe session lifecycle
    try:
        async with AsyncSessionLocal() as db:
            try:
                await set_system_rls_context(db)
                now = datetime.now(timezone.utc)

                # 3. Await all async helper functions
                await _handle_trial_ending_warnings(db, now)
                await _handle_trial_conversions(db, now)
                await _handle_expired_subscriptions(db, now)
                await _handle_grace_period_expirations(db, now)

                # 4. Commit all changes in a single transaction
                await db.commit()
                logger.info("Subscription lifecycle job DB updates completed successfully.")
            except Exception as e:
                await db.rollback()
                logger.error(f"Subscription lifecycle job failed and rolled back: {e}", exc_info=True)
    finally:
        # Do not delete a lock acquired by a later job after this one expires.
        try:
            current_token = await redis_client.get(lock_name)
            if current_token == lock_token:
                await redis_client.delete(lock_name)
                logger.debug("Subscription lifecycle lock released.")
            else:
                logger.warning(
                    "Lock token mismatch on release — lock may have expired or been stolen. "
                    f"Expected: {lock_token[:8]}..., Got: {current_token[:8] if current_token else 'None'}..."
                )
        except Exception:
            logger.warning("Could not release subscription lifecycle lock", exc_info=True)


async def _handle_trial_conversions(db: AsyncSession, now: datetime):
    """Convert free_trial → starter_trial when trial ends."""
    stmt = select(Subscription).options(selectinload(Subscription.tenant)).where(
        Subscription.tenant_id != get_settings().free_tenant_id,
        Subscription.plan == PlanType.free_trial,
        Subscription.status == SubscriptionStatus.trial,
        Subscription.ends_at <= now,
    )
    result = await db.execute(stmt)
    expired_trials = result.scalars().all()

    for sub in expired_trials:
        logger.info(f"Converting tenant {sub.tenant_id} from free_trial to starter_trial")
        new_ends_at = now + timedelta(days=14)
        new_grace = new_ends_at + timedelta(days=7)

        sub.plan = PlanType.starter_trial
        sub.status = SubscriptionStatus.starter_trial
        sub.starts_at = now
        sub.ends_at = new_ends_at
        sub.grace_period_ends_at = new_grace

        tenant = sub.tenant
        if tenant:
            tenant.plan = PlanType.starter_trial.value
            tenant.subscription_status = SubscriptionStatus.starter_trial
            tenant.trial_ends_at = new_ends_at
            tenant.subscription_ends_at = new_ends_at
            tenant.grace_period_ends_at = new_grace

            # ✅ Invalidate cache so warnings update immediately
            await invalidate_subscription_cache(tenant.id)


async def _handle_expired_subscriptions(db: AsyncSession, now: datetime):
    """Move active/starter_trial subscriptions to past_due when they expire."""
    stmt = select(Subscription).options(selectinload(Subscription.tenant)).where(
        Subscription.tenant_id != get_settings().free_tenant_id,
        Subscription.status.in_([
            SubscriptionStatus.active,
            SubscriptionStatus.starter_trial,
        ]),
        Subscription.ends_at <= now,
    )
    result = await db.execute(stmt)
    expired = result.scalars().all()

    for sub in expired:
        logger.info(f"Moving tenant {sub.tenant_id} subscription to past_due")
        sub.status = SubscriptionStatus.past_due

        tenant = sub.tenant
        if tenant:
            tenant.subscription_status = SubscriptionStatus.past_due

            # ✅ Invalidate cache
            await invalidate_subscription_cache(tenant.id)

            # ✅ Wrap email in try/except so a failure doesn't rollback the DB transaction
            try:
                await send_subscription_past_due(
                    to=tenant.email,
                    company_name=tenant.name,
                    grace_period_ends_at=sub.grace_period_ends_at.strftime("%d %b %Y") if sub.grace_period_ends_at else "—",
                )
            except Exception as e:
                logger.error(f"Failed to send past due email to {tenant.email}: {e}")


async def _handle_grace_period_expirations(db: AsyncSession, now: datetime):
    """Suspend tenants whose grace period has ended."""
    stmt = select(Subscription).options(selectinload(Subscription.tenant)).where(
        Subscription.tenant_id != get_settings().free_tenant_id,
        Subscription.status == SubscriptionStatus.past_due,
        Subscription.grace_period_ends_at <= now,
    )
    result = await db.execute(stmt)
    grace_expired = result.scalars().all()

    for sub in grace_expired:
        logger.info(f"Suspending tenant {sub.tenant_id} — grace period expired")
        sub.status = SubscriptionStatus.suspended

        tenant = sub.tenant
        if tenant:
            tenant.subscription_status = SubscriptionStatus.suspended

            # ✅ Invalidate cache
            await invalidate_subscription_cache(tenant.id)

            # ✅ Wrap email in try/except
            try:
                await send_subscription_suspended(
                    to=tenant.email,
                    company_name=tenant.name,
                )
            except Exception as e:
                logger.error(f"Failed to send suspended email to {tenant.email}: {e}")


async def _handle_trial_ending_warnings(db: AsyncSession, now: datetime):
    """Warn tenants whose trial ends in 7 days or fewer."""
    warning_threshold = now + timedelta(days=7, hours=12)  # 7.4 days left rounds to 7

    stmt = select(Subscription).options(selectinload(Subscription.tenant)).where(
        Subscription.tenant_id != get_settings().free_tenant_id,
        Subscription.status.in_([
            SubscriptionStatus.trial,
            SubscriptionStatus.starter_trial,
        ]),
        Subscription.ends_at <= warning_threshold,
        Subscription.ends_at > now,
    )
    result = await db.execute(stmt)
    upcoming = result.scalars().all()

    for sub in upcoming:
        tenant = sub.tenant
        if tenant and sub.ends_at:
            # Days left to the nearest whole day (the job runs nightly, trials end at any
            # hour), so each of 7, 3 and 1 comes up exactly once. It used to send the same
            # warning every night for a week.
            days_left = int((sub.ends_at - now).total_seconds() / 86400 + 0.5)  # half rounds up
            if days_left not in _TRIAL_WARNING_DAYS:
                continue

            # ✅ Wrap email in try/except
            try:
                await send_trial_ending_warning(
                    to=tenant.email,
                    company_name=tenant.name,
                    days_left=days_left,
                    trial_ends_at=sub.ends_at.strftime("%d %b %Y"),
                    starter=sub.status == SubscriptionStatus.starter_trial,
                )
            except Exception as e:
                logger.error(f"Failed to send trial ending warning to {tenant.email}: {e}")
