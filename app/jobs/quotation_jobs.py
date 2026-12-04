"""Lifecycle maintenance for standalone quotations."""
import logging
from datetime import datetime, timezone

from sqlalchemy import update

from app.db.database import AsyncSessionLocal, set_system_rls_context
from app.models.quotations import Quotation, QuotationStatus

logger = logging.getLogger(__name__)


async def expire_unaccepted_quotations() -> None:
    """Expire stale offers while retaining their history for tenant reporting."""
    async with AsyncSessionLocal() as db:
        try:
            await set_system_rls_context(db)
            result = await db.execute(update(Quotation).where(
                Quotation.status == QuotationStatus.sent,
                Quotation.share_token_expires_at <= datetime.now(timezone.utc),
            ).values(status=QuotationStatus.expired))
            await db.commit()
            logger.info("Expired %s unaccepted quotations", result.rowcount or 0)
        except Exception:
            await db.rollback()
            logger.exception("Quotation expiry job failed")
            raise
