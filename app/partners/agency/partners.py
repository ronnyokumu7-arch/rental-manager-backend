"""Partner accounts: invite, list, view, edit, email change, suspend, access."""
from datetime import datetime

from fastapi import APIRouter, BackgroundTasks, Depends, Request, status
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.errors import BadRequestError, ConflictError, ValidationFailedError
from app.core.limiter import limiter
from app.db.database import get_db
from app.models.users import User
from app.partners.agency.deps import require_partner_admin
from app.services._email.agency import agency_for_email
from app.partners.agency.lookups import (
    account_status,
    current_agreement,
    get_partner,
    open_assignments,
    statement_for,
)
from app.partners.agency.presenters import agreement_out, partner_out, statement_out, vehicle_out
from app.partners.agency.schemas import (
    PartnerDetailOut,
    PartnerEmailChangeIn,
    PartnerInviteIn,
    PartnerListItemOut,
    PartnerUpdateIn,
    ReasonIn,
)
from app.partners.emails import (
    partner_link,
    send_partner_access_link_email,
    send_partner_email_changed_email,
    send_partner_invite_email,
)
from app.partners.models import Partner, PartnerAgreement, PartnerAgreementStatus, PartnerVehicleAssignment
from app.partners.security import INVITE_TTL, new_opaque_token, utcnow
from app.schemas.standard_response import success_with_data
from app.services.activity_logs.service import ActivityLogService

router = APIRouter(prefix="/partners")
settings = get_settings()

_EMAIL_TAKEN = ConflictError(
    title="Email Already Registered",
    message="This email already has a partner account. Use a different email.",
)


def _issue_invite(partner: Partner, now: datetime) -> str:
    """New single-use link. Any older link stops working."""
    raw, token_hash = new_opaque_token()
    partner.invite_token_hash = token_hash
    partner.invite_expires_at = now + INVITE_TTL
    return raw


async def _log(db: AsyncSession, user: User, action: str, partner: Partner, label: str, **details) -> None:
    await ActivityLogService.log(
        db=db,
        tenant_id=user.tenant_id,
        user_id=user.id,
        action=action,
        label=label,
        target_type="partner",
        target_id=partner.id,
        details={"partner_name": partner.full_name, **details},
    )


@router.post("", status_code=status.HTTP_201_CREATED)
@limiter.limit("20/minute")
async def invite_partner(
    request: Request,
    payload: PartnerInviteIn,
    background_tasks: BackgroundTasks,
    user: User = Depends(require_partner_admin),
    db: AsyncSession = Depends(get_db),
):
    now = utcnow()
    partner = Partner(
        tenant_id=user.tenant_id,
        full_name=payload.full_name,
        email=payload.email,
        phone_number=payload.phone_number,
        created_by=user.id,
    )
    raw = _issue_invite(partner, now)
    db.add(partner)
    try:
        await db.flush()
    except IntegrityError:
        await db.rollback()
        raise _EMAIL_TAKEN
    await db.refresh(partner)  # load database-filled columns (created_at...)
    await _log(db, user, "partner_invited", partner, "Partner Invited", email=partner.email)
    name = await agency_for_email(db, user.tenant_id)  # name + contact details, for the emails
    await db.commit()

    background_tasks.add_task(
        send_partner_invite_email, partner.email, partner.full_name, name, raw, f"{partner.invite_expires_at:%d %B %Y}"
    )
    # The link is returned so the agency can also share it directly (e.g. WhatsApp).
    # The partner has no data yet, so this grants nothing beyond what the email does.
    return success_with_data(
        "Partner Invited",
        f"We've emailed {partner.full_name} an invite. It expires in 7 days.",
        {
            "partner": partner_out(partner).model_dump(mode="json"),
            "invite_link": partner_link("/partner/setup", email=partner.email, token=raw),
        },
    )


@router.get("", response_model=list[PartnerListItemOut])
async def list_partners(
    user: User = Depends(require_partner_admin),
    db: AsyncSession = Depends(get_db),
):
    tenant_id = user.tenant_id
    partners = (
        await db.execute(select(Partner).where(Partner.tenant_id == tenant_id).order_by(Partner.full_name))
    ).scalars().all()

    counts = dict(
        (
            await db.execute(
                select(PartnerVehicleAssignment.partner_id, func.count())
                .where(
                    PartnerVehicleAssignment.tenant_id == tenant_id,
                    PartnerVehicleAssignment.unassigned_at.is_(None),
                )
                .group_by(PartnerVehicleAssignment.partner_id)
            )
        ).all()
    )
    agreements: dict[int, PartnerAgreement] = {}
    for agreement in (
        await db.execute(
            select(PartnerAgreement)
            .where(PartnerAgreement.tenant_id == tenant_id)
            .order_by(PartnerAgreement.starts_on, PartnerAgreement.id)
        )
    ).scalars():
        current = agreements.get(agreement.partner_id)
        # Active wins; otherwise the latest ended one.
        if current is None or current.status != PartnerAgreementStatus.active:
            agreements[agreement.partner_id] = agreement

    return [
        PartnerListItemOut(
            id=p.id,
            full_name=p.full_name,
            email=p.email,
            phone_number=p.phone_number,
            account_status=account_status(p),
            agreement_status=agreements[p.id].status.value if p.id in agreements else None,
            agreement_starts_on=agreements[p.id].starts_on if p.id in agreements else None,
            vehicle_count=counts.get(p.id, 0),
            created_at=p.created_at,
        )
        for p in partners
    ]


@router.get("/{partner_id}", response_model=PartnerDetailOut)
async def get_partner_detail(
    partner_id: int,
    user: User = Depends(require_partner_admin),
    db: AsyncSession = Depends(get_db),
):
    partner = await get_partner(db, user.tenant_id, partner_id)
    agreement = await current_agreement(db, user.tenant_id, partner_id)
    vehicles = await open_assignments(db, user.tenant_id, partner_id)
    statement = await statement_for(db, user.tenant_id, partner_id, agreement, utcnow())
    return PartnerDetailOut(
        partner=partner_out(partner),
        agreement=agreement_out(agreement),
        vehicles=[vehicle_out(a, v) for a, v in vehicles],
        statement=statement_out(statement),
    )


@router.patch("/{partner_id}")
@limiter.limit("30/minute")
async def update_partner(
    request: Request,
    partner_id: int,
    payload: PartnerUpdateIn,
    user: User = Depends(require_partner_admin),
    db: AsyncSession = Depends(get_db),
):
    changes = payload.model_dump(exclude_unset=True)
    if "full_name" in changes and not changes["full_name"]:
        raise ValidationFailedError(
            title="Name Required", message="A partner needs a name.", field_errors={"full_name": "Required"}
        )
    if not changes:
        raise BadRequestError(title="Nothing To Update", message="No changes were sent.")

    partner = await get_partner(db, user.tenant_id, partner_id, for_update=True)
    for field, value in changes.items():
        setattr(partner, field, value)
    # Payout details are logged by field name only, never their values.
    await _log(db, user, "partner_updated", partner, "Partner Updated", fields=sorted(changes))
    await db.commit()
    return success_with_data(
        "Partner Updated", "The partner's details were saved.", {"partner": partner_out(partner).model_dump(mode="json")}
    )


@router.post("/{partner_id}/email")
@limiter.limit("10/minute")
async def change_partner_email(
    request: Request,
    partner_id: int,
    payload: PartnerEmailChangeIn,
    background_tasks: BackgroundTasks,
    user: User = Depends(require_partner_admin),
    db: AsyncSession = Depends(get_db),
):
    partner = await get_partner(db, user.tenant_id, partner_id, for_update=True)
    old_email = partner.email
    if payload.email.lower() == (old_email or "").lower():
        raise BadRequestError(title="Same Email", message="That's already this partner's email.")

    now = utcnow()
    partner.email = payload.email
    partner.email_verified = False
    # A pending invite was addressed to the old email; reissue it to the new one.
    raw = _issue_invite(partner, now) if not partner.password_hash else None
    try:
        await db.flush()
    except IntegrityError:
        await db.rollback()
        raise _EMAIL_TAKEN
    await _log(db, user, "partner_email_changed", partner, "Partner Email Changed", old_email=old_email, new_email=partner.email)
    name = await agency_for_email(db, user.tenant_id)  # name + contact details, for the emails
    await db.commit()

    background_tasks.add_task(send_partner_email_changed_email, old_email, partner.full_name, name, partner.email)
    if raw:
        background_tasks.add_task(
            send_partner_invite_email, partner.email, partner.full_name, name, raw, f"{partner.invite_expires_at:%d %B %Y}"
        )
    message = f"Email changed to {partner.email}. We've let the old address know."
    if raw:
        message += " A new invite was sent to the new address."
    return success_with_data("Email Changed", message, {"partner": partner_out(partner).model_dump(mode="json")})


@router.post("/{partner_id}/suspend")
@limiter.limit("20/minute")
async def suspend_partner(
    request: Request,
    partner_id: int,
    payload: ReasonIn,
    user: User = Depends(require_partner_admin),
    db: AsyncSession = Depends(get_db),
):
    partner = await get_partner(db, user.tenant_id, partner_id, for_update=True)
    if partner.is_suspended:
        raise BadRequestError(title="Already Suspended", message="This partner is already suspended.")
    partner.is_suspended = True
    partner.suspension_reason = payload.reason
    await _log(db, user, "partner_suspended", partner, "Partner Suspended", reason=payload.reason)
    await db.commit()
    # Their next request or refresh is refused (checked on every request).
    return success_with_data(
        "Partner Suspended",
        f"{partner.full_name} can no longer sign in. Their cars and money records are unchanged.",
        {"partner": partner_out(partner).model_dump(mode="json")},
    )


@router.post("/{partner_id}/reactivate")
@limiter.limit("20/minute")
async def reactivate_partner(
    request: Request,
    partner_id: int,
    user: User = Depends(require_partner_admin),
    db: AsyncSession = Depends(get_db),
):
    partner = await get_partner(db, user.tenant_id, partner_id, for_update=True)
    if not partner.is_suspended:
        raise BadRequestError(title="Not Suspended", message="This partner isn't suspended.")
    partner.is_suspended = False
    partner.suspension_reason = None
    await _log(db, user, "partner_reactivated", partner, "Partner Reactivated")
    await db.commit()
    return success_with_data(
        "Partner Reactivated",
        f"{partner.full_name} can sign in again.",
        {"partner": partner_out(partner).model_dump(mode="json")},
    )


@router.post("/{partner_id}/access-link")
@limiter.limit("10/minute")
async def send_access_link(
    request: Request,
    partner_id: int,
    background_tasks: BackgroundTasks,
    user: User = Depends(require_partner_admin),
    db: AsyncSession = Depends(get_db),
):
    """Re-send the invite, or help a partner who lost access: their password
    is cleared, every session ends, and a fresh setup link is emailed. The
    link is never returned to the agency for accounts already in use."""
    partner = await get_partner(db, user.tenant_id, partner_id, for_update=True)
    if partner.is_suspended:
        raise BadRequestError(title="Partner Suspended", message="Reactivate this partner first.")

    now = utcnow()
    was_set_up = bool(partner.password_hash)
    raw = _issue_invite(partner, now)
    if was_set_up:
        # Kills every access token (issued before now) and refresh session
        # (created before now); the partner sets a new password via the link.
        partner.password_hash = None
        partner.password_changed_at = now
        partner.failed_login_attempts = 0
        partner.account_locked_until = None
    action = "partner_access_link_sent" if was_set_up else "partner_invite_resent"
    await _log(db, user, action, partner, "Partner Sign-in Link Sent" if was_set_up else "Partner Invite Resent")
    name = await agency_for_email(db, user.tenant_id)  # name + contact details, for the emails
    await db.commit()

    expires = f"{partner.invite_expires_at:%d %B %Y}"
    if was_set_up:
        background_tasks.add_task(send_partner_access_link_email, partner.email, partner.full_name, name, raw, expires)
        return success_with_data(
            "Sign-in Link Sent",
            f"We've emailed {partner.full_name} a link to choose a new password. They've been signed out everywhere.",
            {"partner": partner_out(partner).model_dump(mode="json")},
        )
    background_tasks.add_task(send_partner_invite_email, partner.email, partner.full_name, name, raw, expires)
    return success_with_data(
        "Invite Resent",
        f"We've emailed {partner.full_name} a new invite. The old link no longer works.",
        {
            "partner": partner_out(partner).model_dump(mode="json"),
            "invite_link": partner_link("/partner/setup", email=partner.email, token=raw),
        },
    )
