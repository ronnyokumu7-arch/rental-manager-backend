"""Partnership agreements: activate, end, attach the signed document.

The agreement's start date anchors the payout calendar, so it is fixed once
set. To change it, end the agreement and activate a new one.
"""
from datetime import timedelta

from fastapi import APIRouter, Depends, File, Request, UploadFile, status
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import BadRequestError, ConflictError
from app.core.limiter import limiter
from app.db.database import get_db
from app.models.users import User
from app.partners.agency.deps import require_partner_admin
from app.partners.agency.lookups import (
    current_agreement,
    get_partner,
    local_today,
    open_assignments,
    require_active_agreement,
)
from app.partners.agency.presenters import agreement_out
from app.partners.agency.schemas import AgreementActivateIn, AgreementEndIn
from app.partners.models import PartnerAgreement, PartnerAgreementStatus
from app.partners.security import utcnow
from app.schemas.standard_response import success_with_data
from app.services.activity_logs.service import ActivityLogService
from app.services.storage import upload_file

router = APIRouter(prefix="/partners")

MAX_BACKDATE = timedelta(days=365)
MAX_FUTURE = timedelta(days=90)


async def _log(db: AsyncSession, user: User, action: str, label: str, agreement: PartnerAgreement, **details) -> None:
    await ActivityLogService.log(
        db=db,
        tenant_id=user.tenant_id,
        user_id=user.id,
        action=action,
        label=label,
        target_type="partner",
        target_id=agreement.partner_id,
        details={"agreement_id": agreement.id, **details},
    )


@router.post("/{partner_id}/agreement", status_code=status.HTTP_201_CREATED)
@limiter.limit("10/minute")
async def activate_agreement(
    request: Request,
    partner_id: int,
    payload: AgreementActivateIn,
    user: User = Depends(require_partner_admin),
    db: AsyncSession = Depends(get_db),
):
    partner = await get_partner(db, user.tenant_id, partner_id, for_update=True)
    existing = await current_agreement(db, user.tenant_id, partner_id)
    if existing is not None and existing.status == PartnerAgreementStatus.active:
        raise ConflictError(
            title="Agreement Already Active",
            message=f"{partner.full_name} already has an active agreement. End it before starting a new one.",
        )
    if existing is not None and existing.ended_on and payload.starts_on <= existing.ended_on:
        raise BadRequestError(
            title="Overlapping Agreement",
            message=f"The previous agreement ran until {existing.ended_on:%d %b %Y}. Start the new one after that.",
        )

    today = local_today(utcnow())
    if not today - MAX_BACKDATE <= payload.starts_on <= today + MAX_FUTURE:
        raise BadRequestError(
            title="Start Date Out Of Range",
            message="Choose a start date within the last 12 months or the next 90 days.",
        )

    agreement = PartnerAgreement(
        tenant_id=user.tenant_id,
        partner_id=partner.id,
        status=PartnerAgreementStatus.active,
        starts_on=payload.starts_on,
        notes=payload.notes,
        created_by=user.id,
    )
    db.add(agreement)
    try:
        await db.flush()
    except IntegrityError:  # a concurrent activation won the race
        await db.rollback()
        raise ConflictError(title="Agreement Already Active", message="This partner already has an active agreement.")
    await db.refresh(agreement)  # load database-filled columns (activated_at...)
    await _log(db, user, "partner_agreement_activated", "Partner Agreement Activated", agreement, starts_on=str(payload.starts_on))
    await db.commit()
    return success_with_data(
        "Agreement Activated",
        f"The partnership with {partner.full_name} is live from {payload.starts_on:%d %b %Y}. "
        f"Payday is the {_payday_text(payload.starts_on.day)} of each month.",
        {"agreement": agreement_out(agreement).model_dump(mode="json")},
    )


@router.post("/{partner_id}/agreement/end")
@limiter.limit("10/minute")
async def end_agreement(
    request: Request,
    partner_id: int,
    payload: AgreementEndIn,
    user: User = Depends(require_partner_admin),
    db: AsyncSession = Depends(get_db),
):
    partner = await get_partner(db, user.tenant_id, partner_id, for_update=True)
    agreement = await require_active_agreement(db, user.tenant_id, partner_id, for_update=True)
    if await open_assignments(db, user.tenant_id, partner_id):
        raise BadRequestError(
            title="Cars Still Assigned",
            message="Remove this partner's cars before ending the agreement.",
        )
    today = local_today(utcnow())
    if not agreement.starts_on <= payload.ended_on <= today:
        raise BadRequestError(
            title="Invalid End Date",
            message=f"Choose a date between {agreement.starts_on:%d %b %Y} and today.",
        )

    agreement.status = PartnerAgreementStatus.ended
    agreement.ended_on = payload.ended_on
    agreement.ended_at = utcnow()
    agreement.ended_by = user.id
    agreement.end_reason = payload.reason
    await _log(db, user, "partner_agreement_ended", "Partner Agreement Ended", agreement, ended_on=str(payload.ended_on), reason=payload.reason)
    await db.commit()
    return success_with_data(
        "Agreement Ended",
        f"The partnership with {partner.full_name} ended on {payload.ended_on:%d %b %Y}. "
        "Any balance still owed stays on their statement until it's paid.",
        {"agreement": agreement_out(agreement).model_dump(mode="json")},
    )


@router.post("/{partner_id}/agreement/document")
@limiter.limit("10/minute")
async def upload_agreement_document(
    request: Request,
    partner_id: int,
    file: UploadFile = File(...),
    user: User = Depends(require_partner_admin),
    db: AsyncSession = Depends(get_db),
):
    await get_partner(db, user.tenant_id, partner_id)
    agreement = await current_agreement(db, user.tenant_id, partner_id, for_update=True)
    if agreement is None:
        raise BadRequestError(title="No Agreement", message="Activate the agreement before attaching its document.")

    agreement.document_url = await upload_file(file, user.tenant_id, "contract")
    await _log(db, user, "partner_agreement_document_uploaded", "Partner Agreement Document Uploaded", agreement)
    await db.commit()
    return success_with_data(
        "Document Attached",
        "The signed agreement was attached.",
        {"agreement": agreement_out(agreement).model_dump(mode="json")},
    )


def _payday_text(day: int) -> str:
    text = f"{day}{_suffix(day)}"
    return text + " (or the last day of shorter months)" if day > 28 else text


def _suffix(day: int) -> str:
    if 11 <= day % 100 <= 13:
        return "th"
    return {1: "st", 2: "nd", 3: "rd"}.get(day % 10, "th")
