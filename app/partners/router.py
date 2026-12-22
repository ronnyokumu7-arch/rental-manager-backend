"""All partner portal routes, mounted once in main.py under /api/v1."""
import logging

from fastapi import APIRouter, Depends
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.database import get_db
from app.models.notifications import NotificationPriority, NotificationType
from app.models.tenants import Tenant

from app.partners.agency.router import router as agency_router
from app.partners.auth import router as auth_router
from app.partners.devices import router as devices_router
from app.partners.sign_ins import router as sign_ins_router
from app.partners.email_change import router as email_change_router
from app.partners.dependencies import get_current_partner
from app.partners.models import Partner
from app.partners.portal.car_care import router as car_care_router
from app.partners.portal.car_submission_routes import router as car_submission_router
from app.partners.portal.clause_change_routes import router as clause_change_router
from app.partners.portal.contract_routes import router as contract_router
from app.partners.portal.routes import router as portal_router
from app.partners.portal.time_off_routes import router as time_off_router
from app.partners.schemas import PartnerContactIn, PartnerOut
from app.services.notification import NotificationService

logger = logging.getLogger(__name__)

me_router = APIRouter(prefix="/partner", tags=["partner-portal"])


@me_router.get("/me", response_model=PartnerOut)
async def read_me(partner: Partner = Depends(get_current_partner)) -> Partner:
    return partner


@me_router.patch("/me", response_model=PartnerOut)
async def update_me(
    payload: PartnerContactIn,
    partner: Partner = Depends(get_current_partner),
    db: AsyncSession = Depends(get_db),
) -> Partner:
    """A partner keeps their own phone number up to date. The agency is told."""
    if payload.phone_number == partner.phone_number:
        return partner
    partner.phone_number = payload.phone_number
    owner_id = (await db.execute(select(Tenant.owner_id).where(Tenant.id == partner.tenant_id))).scalar_one_or_none()
    if owner_id is not None:
        await NotificationService.create(
            db=db,
            tenant_id=partner.tenant_id,
            user_ids=owner_id,
            type=NotificationType.system,
            priority=NotificationPriority.low,
            title=f"{partner.full_name} updated their phone",
            message=(
                f"New number: {payload.phone_number}." if payload.phone_number
                else f"{partner.full_name} removed their phone number."
            ),
            action_url=f"/dashboard/partners/{partner.id}",
            payload={"partner_id": partner.id, "action_label": "Open partner"},
        )
    await db.commit()
    await db.refresh(partner)
    logger.info("partner_phone_updated partner_id=%s tenant_id=%s", partner.id, partner.tenant_id)
    return partner


router = APIRouter()
router.include_router(auth_router)
router.include_router(email_change_router)
router.include_router(devices_router)
router.include_router(sign_ins_router)
router.include_router(me_router)
# The partner's own cars, trips and money (partner tokens, /partner/*).
router.include_router(portal_router)
router.include_router(car_care_router)
router.include_router(time_off_router)
router.include_router(car_submission_router)
router.include_router(contract_router)
router.include_router(clause_change_router)
# Agency admins managing their partners (staff tokens, /partners/*).
router.include_router(agency_router)
