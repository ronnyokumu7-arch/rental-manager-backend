"""Daily clean-up of client invites (see services/invited_clients.py)."""
import logging

from app.db.database import AsyncSessionLocal, set_system_rls_context
from app.services.invited_clients import purge_invites

logger = logging.getLogger(__name__)


async def purge_stale_invites() -> None:
    """Invited clients 7 days past their link's expiry are deleted for good,
    with links left over from before invites became client rows."""
    async with AsyncSessionLocal() as db:
        try:
            await set_system_rls_context(db)
            rows, links = await purge_invites(db)
            logger.info("Invite clean-up: %s invited clients and %s old links deleted", rows, links)
        except Exception:
            await db.rollback()
            logger.exception("Invite clean-up job failed")
            raise
