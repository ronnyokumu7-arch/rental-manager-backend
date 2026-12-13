"""Scheduled retention cleanup for user notifications."""

import logging

from app.db.database import AsyncSessionLocal, set_system_rls_context
from app.services.notification import NotificationService

logger = logging.getLogger(__name__)


async def run_notification_retention_cleanup() -> None:
    """Remove read notifications after 30 days and archived ones after 90 days."""
    async with AsyncSessionLocal() as db:
        try:
            await set_system_rls_context(db)
            deleted = await NotificationService.archive_old_read_notifications(
                db, days_to_keep=30, archived_days_to_keep=90
            )
            logger.info("Notification retention cleanup removed %s records", deleted)
        except Exception:
            await db.rollback()
            logger.exception("Notification retention cleanup failed")
