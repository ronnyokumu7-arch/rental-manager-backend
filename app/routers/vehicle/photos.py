"""Photos of an agency's car: list, add (up to MAX_VEHICLE_PHOTOS, 4), remove, and pick the cover.

The first photo (position 0) is the cover. Same access as the car's documents:
the car must belong to the caller's agency.
"""
from fastapi import APIRouter, Depends, File, Request, UploadFile
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import BadRequestError, NotFoundError
from app.core.limiter import limiter
from app.db.database import get_db
from app.dependencies.auth import get_current_user
from app.dependencies.subscription import require_active_subscription
from app.models.users import User
from app.models.vehicle_photo import MAX_VEHICLE_PHOTOS, VehiclePhoto
from app.services.cache import invalidate_vehicle_cache
from app.services.storage import delete_file, upload_file
from ._helpers import get_authorized_vehicle_async

router = APIRouter()

PHOTO_TYPES = {"image/jpeg", "image/png", "image/webp", "image/heic", "image/heif", "image/avif"}
MAX_PHOTO_BYTES = 15 * 1024 * 1024


class VehiclePhotoOut(BaseModel):
    id: int
    url: str
    position: int
    is_cover: bool


async def _photos(db: AsyncSession, vehicle_id: int) -> list[VehiclePhoto]:
    rows = await db.execute(
        select(VehiclePhoto).where(VehiclePhoto.vehicle_id == vehicle_id).order_by(VehiclePhoto.position, VehiclePhoto.id)
    )
    return list(rows.scalars().all())


def _out(photos: list[VehiclePhoto]) -> list[VehiclePhotoOut]:
    return [VehiclePhotoOut(id=p.id, url=p.url, position=i, is_cover=i == 0) for i, p in enumerate(photos)]


def _renumber(photos: list[VehiclePhoto]) -> None:
    for i, p in enumerate(photos):
        p.position = i


@router.get("/{vehicle_id}/photos", response_model=list[VehiclePhotoOut])
async def list_vehicle_photos(
    vehicle_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    vehicle = await get_authorized_vehicle_async(vehicle_id, current_user, db)
    return _out(await _photos(db, vehicle.id))


@router.post("/{vehicle_id}/photos", response_model=list[VehiclePhotoOut])
@limiter.limit("30/minute")
async def add_vehicle_photo(
    request: Request,
    vehicle_id: int,
    file: UploadFile = File(...),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_active_subscription),
):
    vehicle = await get_authorized_vehicle_async(vehicle_id, current_user, db)
    if file.content_type not in PHOTO_TYPES:
        raise BadRequestError(title="Photos only", message="Upload a photo of the car (JPG, PNG, WebP or HEIC).")
    if file.size is not None and file.size > MAX_PHOTO_BYTES:
        raise BadRequestError(title="Photo too large", message="The photo is over 15 MB. Please choose a smaller one.")
    photos = await _photos(db, vehicle.id)
    if len(photos) >= MAX_VEHICLE_PHOTOS:
        raise BadRequestError(
            title="Photo limit reached",
            message=f"A car can have up to {MAX_VEHICLE_PHOTOS} photos. Remove one to add another.",
        )
    url = await upload_file(file, vehicle.tenant_id, "vehicle")
    db.add(
        VehiclePhoto(
            tenant_id=vehicle.tenant_id,
            vehicle_id=vehicle.id,
            url=url,
            position=len(photos),
            uploaded_by_user_id=current_user.id,
        )
    )
    await db.commit()
    await invalidate_vehicle_cache(vehicle.tenant_id)
    return _out(await _photos(db, vehicle.id))


async def _photo_or_404(db: AsyncSession, vehicle_id: int, photo_id: int) -> tuple[list[VehiclePhoto], VehiclePhoto]:
    photos = await _photos(db, vehicle_id)
    photo = next((p for p in photos if p.id == photo_id), None)
    if photo is None:
        raise NotFoundError(title="Photo not found", message="This photo was already removed.")
    return photos, photo


@router.delete("/{vehicle_id}/photos/{photo_id}", response_model=list[VehiclePhotoOut])
async def remove_vehicle_photo(
    vehicle_id: int,
    photo_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_active_subscription),
):
    vehicle = await get_authorized_vehicle_async(vehicle_id, current_user, db)
    photos, photo = await _photo_or_404(db, vehicle.id, photo_id)
    url = photo.url
    await db.delete(photo)
    remaining = [p for p in photos if p.id != photo_id]
    _renumber(remaining)
    await db.commit()
    delete_file(url, vehicle.tenant_id)
    await invalidate_vehicle_cache(vehicle.tenant_id)
    return _out(remaining)


@router.post("/{vehicle_id}/photos/{photo_id}/cover", response_model=list[VehiclePhotoOut])
async def set_vehicle_cover_photo(
    vehicle_id: int,
    photo_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_active_subscription),
):
    vehicle = await get_authorized_vehicle_async(vehicle_id, current_user, db)
    photos, photo = await _photo_or_404(db, vehicle.id, photo_id)
    ordered = [photo] + [p for p in photos if p.id != photo_id]
    _renumber(ordered)
    await db.commit()
    await invalidate_vehicle_cache(vehicle.tenant_id)
    return _out(ordered)
