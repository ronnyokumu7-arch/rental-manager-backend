"""
Unified Drivers CRUD — tenant-scoped.

✅ SECURITY:
  * Strict tenant isolation via current_user.tenant_id on EVERY query.
    Platform admins (tenant_id NULL) get 403 — no cross-tenant driver PII.
  * List responses use DriverListOut (masked PII, no document keys).
  * Archive is guarded: a driver with active assignments cannot be archived.
  * No hard delete — operational records are preserved (archive only).

✅ UNIFIED MODEL:
  * Supports in_house, contracted, and client employment types.
  * Client drivers must be linked to a valid tenant client.
  * Identity engine integration: driver-vs-driver + cross-entity (client) checks.

✅ CACHING:
  * List endpoint uses Redis cache (5m TTL) for fast reads.
  * Write operations (create/update/archive/restore) invalidate the cache.

✅ ERROR SYSTEM: typed AppException subclasses (app.core.errors).
"""
from datetime import datetime, timezone
from typing import Optional, List

from fastapi import APIRouter, Depends, Query, Request, status
from pydantic import BaseModel
from sqlalchemy import select, or_
from sqlalchemy.orm import selectinload
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import AuthorizationError, BadRequestError, ConflictError, NotFoundError
from app.core.limiter import limiter
from app.core.phone import phone_search_fragment
from app.db.database import get_db
from app.dependencies.auth import get_current_user
from app.models.bookings import Booking, BookingStatus
from app.models.clients import Client
from app.models.drivers import Driver, DriverStatus, DriverEmploymentType
from app.models.users import User
from app.schemas.driver import (
    DriverCreate, DriverListOut, DriverOut, DriverUpdate,
)
from app.schemas.pagination import PaginatedResponse, paginate_items
from app.services.cache import (
    get_cached_driver_list, set_cached_driver_list, invalidate_driver_cache
)
from app.services.client_identity import collect_driver_identity_conflicts

# ✅ PREFIX lives HERE (main.py only adds /api/v1) — matches every other router
router = APIRouter(prefix="/drivers", tags=["drivers"])

ACTIVE_STATUSES = [
    BookingStatus.pending, BookingStatus.confirmed, BookingStatus.active,
]


def _require_tenant_id(current_user: User) -> int:
    """Strict tenant context — platform admins cannot touch driver PII."""
    if current_user.tenant_id is None:
        raise AuthorizationError(
            title="Tenant Context Required",
            message="Platform administrators cannot manage tenant drivers. Please log in as a tenant user.",
        )
    return current_user.tenant_id


async def _get_driver_or_404(
    db: AsyncSession, driver_id: int, tenant_id: int,
) -> Driver:
    stmt = select(Driver).where(
        Driver.id == driver_id,
        Driver.tenant_id == tenant_id,
    )
    driver = (await db.execute(stmt)).scalars().first()
    if not driver:
        raise NotFoundError(
            title="Driver Not Found",
            message="We couldn't find this driver, or you may not have access to them.",
        )
    return driver


async def _has_active_assignments(db: AsyncSession, driver_id: int) -> bool:
    stmt = select(Booking.id).where(
        Booking.driver_id == driver_id,
        Booking.is_archived == False,
        Booking.status.in_(ACTIVE_STATUSES),
    )
    return (await db.execute(stmt)).scalars().first() is not None


async def _validate_client_linkage(db: AsyncSession, tenant_id: int, client_id: Optional[int]) -> None:
    """Ensure linked client exists and belongs to the current tenant."""
    if client_id is None:
        return
    stmt = select(Client.id).where(
        Client.id == client_id,
        Client.tenant_id == tenant_id,
    )
    if not (await db.execute(stmt)).scalars().first():
        raise NotFoundError(
            title="Client Not Found",
            message="The linked client does not exist or does not belong to your tenant.",
        )


def _conflict_error(conflicts) -> ConflictError:
    """Identity-engine conflicts → structured 409."""
    messages = [c.message for c in conflicts]
    return ConflictError(
        title="Duplicate Driver Details",
        message=messages[0] if messages else "A person with these details already exists.",
        details={"conflicts": messages},
    )


# ---------------------------------------------------------------------------
# READ
# ---------------------------------------------------------------------------

@router.get("/", response_model=PaginatedResponse[DriverListOut])
async def list_drivers(
    request: Request,
    status_filter: Optional[DriverStatus] = Query(None, alias="status"),
    employment_type: Optional[DriverEmploymentType] = Query(None),
    client_id: Optional[int] = Query(None),
    include_archived: bool = Query(False),
    search: Optional[str] = Query(None, max_length=100),
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Masked list view — raw PII never leaves this endpoint. Uses cache for base lists."""
    tenant_id = _require_tenant_id(current_user)

    # ✅ Cache integration: Only use cache for simple list views (no search/complex filters)
    use_cache = not search and not status_filter and not employment_type and not client_id
    
    if use_cache:
        cached_data = await get_cached_driver_list(tenant_id, include_archived)
        if cached_data is not None:
            # Reconstruct Pydantic models from cached dicts
            items = [DriverListOut(**d) for d in cached_data]
            return paginate_items(items, total=len(items), page=page, page_size=page_size)

    stmt = select(Driver).where(Driver.tenant_id == tenant_id)
    if not include_archived:
        stmt = stmt.where(Driver.is_archived == False)
    if status_filter is not None:
        stmt = stmt.where(Driver.status == status_filter)
    if employment_type is not None:
        stmt = stmt.where(Driver.employment_type == employment_type.value)
    if client_id is not None:
        stmt = stmt.where(Driver.client_id == client_id)
    if search:
        like = f"%{search}%"
        matches = [Driver.full_name.ilike(like), Driver.phone.ilike(like)]
        digits = phone_search_fragment(search)
        if digits:
            # 0712 345 finds +254712345…
            matches.append(Driver.phone.ilike(f"%{digits}%"))
        stmt = stmt.where(or_(*matches))
    stmt = stmt.order_by(Driver.created_at.desc())

    drivers = (await db.execute(stmt)).scalars().all()
    items = [DriverListOut.from_driver(d) for d in drivers]

    # ✅ Populate cache if it was a simple list request
    if use_cache:
        await set_cached_driver_list(
            tenant_id, include_archived, [d.model_dump() for d in items]
        )

    return paginate_items(items, total=len(items), page=page, page_size=page_size)


@router.get("/{driver_id}", response_model=DriverOut)
async def get_driver(
    request: Request,
    driver_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Full detail (PII + document keys) — strictly within the tenant."""
    tenant_id = _require_tenant_id(current_user)
    return await _get_driver_or_404(db, driver_id, tenant_id)


# ---------------------------------------------------------------------------
# CREATE / UPDATE
# ---------------------------------------------------------------------------

@router.post("/", response_model=DriverOut, status_code=status.HTTP_201_CREATED)
@limiter.limit("20/minute")
async def create_driver(
    request: Request,
    payload: DriverCreate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    tenant_id = _require_tenant_id(current_user)

    # ✅ Business Rule: Client drivers must be linked to a client
    if payload.employment_type == DriverEmploymentType.client and not payload.client_id:
        raise BadRequestError(
            title="Client Required",
            message="Drivers marked as 'client' must be linked to a specific client account.",
        )

    # ✅ Validate client linkage if provided
    await _validate_client_linkage(db, tenant_id, payload.client_id)

    # ✅ IDENTITY ENGINE: driver-vs-driver + cross-entity (client) checks
    conflicts = await collect_driver_identity_conflicts(
        db, tenant_id,
        phone=payload.phone,
        id_number=payload.id_number,
        dl_number=payload.dl_number,
    )
    if conflicts:
        raise _conflict_error(conflicts)

    driver = Driver(tenant_id=tenant_id, **payload.model_dump())
    db.add(driver)
    await db.commit()
    await db.refresh(driver)

    await invalidate_driver_cache(tenant_id)
    return driver


@router.patch("/{driver_id}", response_model=DriverOut)
@limiter.limit("30/minute")
async def update_driver(
    request: Request,
    driver_id: int,
    payload: DriverUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    tenant_id = _require_tenant_id(current_user)
    driver = await _get_driver_or_404(db, driver_id, tenant_id)

    update_data = payload.model_dump(exclude_unset=True)

    # ✅ Validate client linkage if being updated
    if "client_id" in update_data:
        await _validate_client_linkage(db, tenant_id, update_data["client_id"])

    # ✅ Business Rule: If changing to client type, ensure client_id is present
    final_employment_type = update_data.get("employment_type", driver.employment_type)
    final_client_id = update_data.get("client_id", driver.client_id)
    
    if final_employment_type == DriverEmploymentType.client and not final_client_id:
        raise BadRequestError(
            title="Client Required",
            message="Drivers marked as 'client' must be linked to a specific client account.",
        )

    # ✅ IDENTITY ENGINE: only run if identity fields are being touched
    identity_keys = {"phone", "id_number", "dl_number"}
    if identity_keys & update_data.keys():
        final_phone = update_data.get("phone", driver.phone)
        final_id = update_data.get("id_number", driver.id_number)
        final_dl = update_data.get("dl_number", driver.dl_number)

        conflicts = await collect_driver_identity_conflicts(
            db, tenant_id,
            phone=final_phone,
            id_number=final_id,
            dl_number=final_dl,
            exclude_driver_id=driver.id,
        )
        if conflicts:
            raise _conflict_error(conflicts)

    for field, value in update_data.items():
        setattr(driver, field, value)

    await db.commit()
    await db.refresh(driver)

    await invalidate_driver_cache(tenant_id)
    return driver


# ---------------------------------------------------------------------------
# ARCHIVE / RESTORE (no hard delete — records preserved)
# ---------------------------------------------------------------------------

@router.post("/{driver_id}/archive", response_model=DriverOut)
@limiter.limit("10/minute")
async def archive_driver(
    request: Request,
    driver_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    tenant_id = _require_tenant_id(current_user)
    driver = await _get_driver_or_404(db, driver_id, tenant_id)

    if driver.is_archived:
        raise BadRequestError(
            title="Already Archived",
            message="This driver is already archived.",
        )
    if await _has_active_assignments(db, driver_id):
        raise ConflictError(
            title="Active Assignments",
            message="This driver has active assignments. Complete or reassign them before archiving.",
        )

    driver.is_archived = True
    driver.archived_at = datetime.now(timezone.utc)
    await db.commit()
    await db.refresh(driver)

    await invalidate_driver_cache(tenant_id)
    return driver


@router.post("/{driver_id}/restore", response_model=DriverOut)
@limiter.limit("10/minute")
async def restore_driver(
    request: Request,
    driver_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    tenant_id = _require_tenant_id(current_user)
    driver = await _get_driver_or_404(db, driver_id, tenant_id)

    if not driver.is_archived:
        raise BadRequestError(
            title="Not Archived",
            message="This driver is not archived, so there's nothing to restore.",
        )

    driver.is_archived = False
    driver.archived_at = None
    await db.commit()
    await db.refresh(driver)

    await invalidate_driver_cache(tenant_id)
    return driver


# ---------------------------------------------------------------------------
# TRIPS (driver profile page)
# ---------------------------------------------------------------------------

class DriverTripOut(BaseModel):
    """One booking this driver is assigned to. No prices."""
    id: int
    booking_number: str
    status: str
    service_type: str
    start_date: datetime
    end_date: datetime
    billable_days: Optional[int] = None
    vehicle_name: Optional[str] = None
    vehicle_plate: Optional[str] = None
    client_name: Optional[str] = None


@router.get("/{driver_id}/trips", response_model=List[DriverTripOut])
async def list_driver_trips(
    request: Request,
    driver_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """The driver's bookings, newest first — strictly within the tenant."""
    tenant_id = _require_tenant_id(current_user)
    await _get_driver_or_404(db, driver_id, tenant_id)
    stmt = (
        select(Booking)
        .options(selectinload(Booking.vehicle), selectinload(Booking.client))
        .where(
            Booking.tenant_id == tenant_id,
            Booking.driver_id == driver_id,
            Booking.is_archived == False,  # noqa: E712
        )
        .order_by(Booking.start_date.desc())
        .limit(200)
    )
    bookings = (await db.execute(stmt)).scalars().all()
    return [
        DriverTripOut(
            id=b.id,
            booking_number=b.booking_number,
            status=b.status.value if hasattr(b.status, "value") else str(b.status),
            service_type=b.service_type,
            start_date=b.start_date,
            end_date=b.end_date,
            billable_days=b.billable_days,
            vehicle_name=f"{b.vehicle.make} {b.vehicle.model}" if b.vehicle else None,
            vehicle_plate=b.vehicle.plate_number if b.vehicle else None,
            client_name=b.client.full_name if b.client else None,
        )
        for b in bookings
    ]
