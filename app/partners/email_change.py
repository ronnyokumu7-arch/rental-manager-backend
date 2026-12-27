"""A partner moves their sign-in to a new email, confirmed from that inbox.

1. Signed in, the partner proves their password and names the new address.
   The current address is warned; the new one gets a 24-hour link.
2. Opening the link switches the email. No agency approval is needed: owning
   the new inbox is the proof. The agency is told.

The link is a signed token, not a database row. It is only accepted while the
account still has the email and password it had when the link was issued, so
it works once, a newer request replaces it, and changing the password cancels it.
"""
import logging
from datetime import timedelta
from typing import Optional

import jwt
from fastapi import APIRouter, BackgroundTasks, Depends, Request, Response
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.errors import BadRequestError, ConflictError
from app.core.limiter import limiter
from app.core.security import ALGORITHM
from app.db.database import get_db
from app.models.notifications import NotificationPriority, NotificationType
from app.models.tenants import Tenant
from app.services._email.agency import agency_for_email
from app.partners.auth import _account_blocked, _enter_partner_session, require_current_password
from app.partners.dependencies import get_current_partner
from app.partners.emails import (
    send_partner_confirm_new_email,
    send_partner_email_change_requested_email,
    send_partner_email_now_changed_email,
)
from app.partners.models import Partner
from app.partners.schemas import PartnerEmailChangeRequest, PartnerEmailConfirmIn, PartnerOut
from app.partners.security import as_utc, utcnow
from app.services.notification import NotificationService

logger = logging.getLogger(__name__)
settings = get_settings()

router = APIRouter(prefix="/partner/auth", tags=["partner-auth"])

TOKEN_TYPE = "partner_email_change"
LINK_HOURS = 24

_BAD_LINK = BadRequestError(
    title="Link No Longer Works",
    message="This link has expired or was already used. Ask for a new one from Settings in your partner account.",
)


def _password_stamp(partner: Partner) -> int:
    return int(as_utc(partner.password_changed_at).timestamp()) if partner.password_changed_at else 0


def issue_email_change_token(partner: Partner, new_email: str, now) -> str:
    payload = {
        "type": TOKEN_TYPE,
        "sub": str(partner.id),
        "tid": partner.tenant_id,
        "old": partner.email,
        "new": new_email,
        "pwd": _password_stamp(partner),
        "iat": int(now.timestamp()),
        "exp": int((now + timedelta(hours=LINK_HOURS)).timestamp()),
    }
    return jwt.encode(payload, settings.SECRET_KEY, algorithm=ALGORITHM)


def read_email_change_token(token: str) -> Optional[dict]:
    """The token's claims, or None if it is forged, expired or another kind of token."""
    try:
        claims = jwt.decode(
            token, settings.SECRET_KEY, algorithms=[ALGORITHM], options={"require": ["exp", "sub", "type"]}
        )
    except Exception:
        return None
    if claims.get("type") != TOKEN_TYPE:
        return None
    try:
        int(claims["sub"]), int(claims["tid"]), int(claims["pwd"])
        str(claims["old"]), str(claims["new"])
    except (KeyError, TypeError, ValueError):
        return None
    return claims


async def _tell_agency(db: AsyncSession, partner: Partner, old_email: str) -> None:
    owner_id = (await db.execute(select(Tenant.owner_id).where(Tenant.id == partner.tenant_id))).scalar_one_or_none()
    if owner_id is None:
        return
    await NotificationService.create(
        db=db,
        tenant_id=partner.tenant_id,
        user_ids=owner_id,
        type=NotificationType.system,
        priority=NotificationPriority.normal,
        title=f"{partner.full_name} changed their sign-in email",
        message=f"From {old_email} to {partner.email}. They confirmed the new address from its inbox.",
        action_url=f"/dashboard/partners/{partner.id}",
        payload={"partner_id": partner.id, "action_label": "Open partner"},
    )


@router.post("/change-email")
@limiter.limit("5/minute")
async def request_email_change(
    request: Request,
    response: Response,
    payload: PartnerEmailChangeRequest,
    background_tasks: BackgroundTasks,
    partner: Partner = Depends(get_current_partner),
    db: AsyncSession = Depends(get_db),
):
    now = utcnow()
    await require_current_password(db, response, partner, payload.current_password, now, "change_email")
    if payload.email.lower() == (partner.email or "").lower():
        raise BadRequestError(title="Same Email", message="That's already the email you sign in with.")

    token = issue_email_change_token(partner, payload.email, now)
    name = await agency_for_email(db, partner.tenant_id)  # name + contact details, for the emails

    background_tasks.add_task(send_partner_confirm_new_email, payload.email, partner.full_name, token)
    background_tasks.add_task(send_partner_email_change_requested_email, partner.email, partner.full_name, name, payload.email)
    logger.info("partner_email_change_requested partner_id=%s tenant_id=%s", partner.id, partner.tenant_id)
    return {
        "type": "success",
        "title": "Check Your Inbox",
        "message": f"We sent a link to {payload.email}. Open it within {LINK_HOURS} hours to finish the change. "
        "Until then, keep signing in with your current email.",
    }


@router.post("/confirm-email", response_model=PartnerOut)
@limiter.limit("10/minute")
async def confirm_email_change(
    request: Request,
    payload: PartnerEmailConfirmIn,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
):
    """Opened from the link in the new inbox; no sign-in needed (the inbox is the proof)."""
    claims = read_email_change_token(payload.token)
    if claims is None:
        raise _BAD_LINK
    partner_id, tenant_id = int(claims["sub"]), int(claims["tid"])

    await _enter_partner_session(db, partner_id, tenant_id)
    partner = (
        await db.execute(
            select(Partner).where(Partner.id == partner_id, Partner.tenant_id == tenant_id).with_for_update()
        )
    ).scalar_one_or_none()
    # Used already, replaced by a newer request, or cancelled by a password change.
    if partner is None or partner.email != claims["old"] or _password_stamp(partner) != int(claims["pwd"]):
        raise _BAD_LINK
    blocked = _account_blocked(partner)
    if blocked:
        raise blocked

    old_email = partner.email
    partner.email = claims["new"]
    partner.email_verified = True
    try:
        await db.flush()
    except IntegrityError:
        await db.rollback()
        raise ConflictError(
            title="Email Already In Use",
            message="Another partner account already uses this email, so it can't be moved here. Contact your agency.",
        )
    await _tell_agency(db, partner, old_email)
    name = await agency_for_email(db, tenant_id)  # name + contact details, for the emails
    await db.commit()
    await db.refresh(partner)

    background_tasks.add_task(send_partner_email_now_changed_email, old_email, partner.full_name, name, partner.email)
    logger.info("partner_email_changed_by_partner partner_id=%s tenant_id=%s", partner.id, tenant_id)
    return partner
