"""Lifecycle maintenance for standalone quotations."""
import logging
from datetime import datetime, timezone

from app.db.database import AsyncSessionLocal, set_system_rls_context

logger = logging.getLogger(__name__)


async def expire_unaccepted_quotations() -> None:
    """Daily, all agencies: expire unbooked quotes whose link has ended, and delete
    those that ended 7+ days ago (services/quotations.py)."""
    from app.services.quotations import expire_quotations, purge_closed_quotations
    async with AsyncSessionLocal() as db:
        try:
            await set_system_rls_context(db)
            now = datetime.now(timezone.utc)
            expired = await expire_quotations(db, now)
            deleted = await purge_closed_quotations(db, now)
            await db.commit()
            logger.info("Quotations: %s expired, %s deleted", expired, deleted)
        except Exception:
            await db.rollback()
            logger.exception("Quotation expiry job failed")
            raise
