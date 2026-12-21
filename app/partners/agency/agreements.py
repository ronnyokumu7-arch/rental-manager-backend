"""Partnership agreements: end one that is running.

A partnership starts when its contract is signed by both sides, or when the
agency uploads a paper copy both signed (app.partners.agency.contracts). The
agreement's start date anchors the payout calendar, so it is fixed once set.
"""
from fastapi import APIRouter, Depends, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import BadRequestError
from app.core.limiter import limiter
from app.db.database import get_db
from app.models.users import User
from app.partners.agency.deps import require_partner_admin
from app.partners.agency.lookups import (
    get_partner,
    local_today,
    open_assignments,
    require_active_agreement,
)
from app.partners.agency.presenters import agreement_out
from app.partners.agency.schemas import AgreementEndIn
from app.partners.models import PartnerAgreement, PartnerAgreementStatus
from app.partners.security import utcnow
from app.schemas.standard_response import success_with_data
from app.services.activity_logs.service import ActivityLogService

router = APIRouter(prefix="/partners")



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
async def activate_agreement(partner_id: int, user: User = Depends(require_partner_admin)):
    """Retired: a partnership now starts when its contract is signed (see contracts.py)."""
    raise BadRequestError(
        title="Sign the contract first",
        message="A partnership now starts when both sides sign its contract. "
        "Send the contract from the partner's page, or upload a paper copy you both signed.",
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
async def upload_agreement_document(partner_id: int, user: User = Depends(require_partner_admin)):
    """Retired: signed paper copies are now paper contracts (contracts.py)."""
    raise BadRequestError(
        title="Upload it as a paper contract",
        message="Signed copies now live with the partner's contract. Use 'Upload a signed paper copy' on the partner's page.",
    )
