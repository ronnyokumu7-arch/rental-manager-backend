"""Agency partner management, mounted at /api/v1/partners."""
from fastapi import APIRouter

from app.partners.agency import (
    agreements,
    car_submissions,
    clause_changes,
    contract_template,
    contracts,
    money,
    partners,
    time_off,
    vehicles,
)

router = APIRouter(tags=["partners-agency"])
# Fixed paths (/vehicles/assignable, /contract-template) are registered before /{partner_id}.
router.include_router(vehicles.router)
router.include_router(contract_template.router)
router.include_router(partners.router)
router.include_router(agreements.router)
router.include_router(money.router)
router.include_router(time_off.router)
router.include_router(car_submissions.router)
router.include_router(contracts.router)
router.include_router(clause_changes.router)
