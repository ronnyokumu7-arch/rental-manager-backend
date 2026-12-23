# app/routers/vehicles.py
from fastapi import APIRouter
from .vehicle.management import router as management_router
from .vehicle.lifecycle import router as lifecycle_router
from .vehicle.documents import router as documents_router
from .vehicle.photos import router as photos_router

router = APIRouter(prefix="/vehicles", tags=["vehicles"])

router.include_router(management_router)
router.include_router(lifecycle_router)
router.include_router(documents_router)
router.include_router(photos_router)
