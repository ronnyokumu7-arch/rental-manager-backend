"""All partner portal routes, mounted once in main.py under /api/v1."""
from fastapi import APIRouter, Depends

from app.partners.agency.router import router as agency_router
from app.partners.auth import router as auth_router
from app.partners.dependencies import get_current_partner
from app.partners.models import Partner
from app.partners.portal.car_care import router as car_care_router
from app.partners.portal.car_submission_routes import router as car_submission_router
from app.partners.portal.clause_change_routes import router as clause_change_router
from app.partners.portal.contract_routes import router as contract_router
from app.partners.portal.routes import router as portal_router
from app.partners.portal.time_off_routes import router as time_off_router
from app.partners.schemas import PartnerOut

me_router = APIRouter(prefix="/partner", tags=["partner-portal"])


@me_router.get("/me", response_model=PartnerOut)
async def read_me(partner: Partner = Depends(get_current_partner)) -> Partner:
    return partner


router = APIRouter()
router.include_router(auth_router)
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
