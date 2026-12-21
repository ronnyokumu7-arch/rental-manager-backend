"""Agency uploads of a car's documents: insurance, registration, inspection, service record.

The fleet screens (new car form and the car's Documents tab) call these. Files
go to the agency's compliance folder; the car stores the file's link.
"""
from typing import Literal

from fastapi import APIRouter, Depends, File, Request, UploadFile
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.limiter import limiter
from app.db.database import get_db
from app.dependencies.subscription import require_active_subscription
from app.models.users import User
from app.partners.documents import store_document
from app.schemas.vehicle import VehicleOut
from app.services.cache import invalidate_vehicle_cache
from ._helpers import get_authorized_vehicle_async

router = APIRouter()

VehicleDocument = Literal["insurance", "registration", "inspection", "service"]


@router.post("/{vehicle_id}/upload-{kind}", response_model=VehicleOut)
@limiter.limit("30/minute")
async def upload_vehicle_document(
    request: Request,
    vehicle_id: int,
    kind: VehicleDocument,
    file: UploadFile = File(...),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_active_subscription),
):
    vehicle = await get_authorized_vehicle_async(vehicle_id, current_user, db)
    setattr(vehicle, f"{kind}_doc", await store_document(file, vehicle.tenant_id))
    await db.commit()
    await db.refresh(vehicle)
    await invalidate_vehicle_cache(vehicle.tenant_id)
    return vehicle
