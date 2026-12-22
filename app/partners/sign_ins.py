"""Partner sign-in history (shared rules: app/services/sign_in_history.py).

Only the partner's own session and the system can read these rows; the agency
never sees them.

GET /partner/sign-ins   your last 20 sign-ins and failed attempts (90 days)
"""
from typing import List

from fastapi import APIRouter, Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.limiter import limiter
from app.db.database import get_db
from app.partners.dependencies import get_current_partner
from app.partners.models import Partner, PartnerSignIn
from app.partners.security import utcnow
from app.schemas.auth import SignInOut
from app.services.sign_in_history import SignInBook

SIGN_INS = SignInBook(PartnerSignIn, "partner_id")

router = APIRouter(prefix="/partner", tags=["partner-sign-ins"])


@router.get("/sign-ins", response_model=List[SignInOut])
@limiter.limit("30/minute")
async def my_sign_ins(
    request: Request,
    partner: Partner = Depends(get_current_partner),
    db: AsyncSession = Depends(get_db),
):
    return await SIGN_INS.recent(db, partner.id, utcnow())
