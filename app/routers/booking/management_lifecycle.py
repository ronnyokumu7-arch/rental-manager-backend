"""UPDATE / ARCHIVE / RESTORE / DELETE — post-creation lifecycle.

Editing (price, invoices, contract) lives in services/booking_edit.py.

✅ ACTIVITY FEED: loggers run on eager-loaded snapshots and are committed
(flush-only loggers + post-commit calls require an explicit commit).

✅ ERROR SYSTEM: typed AppException subclasses (app.core.errors).
"""
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, Request, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.errors import (
    BadRequestError,
)
from app.core.limiter import limiter
from app.db.database import get_db
from app.dependencies.auth import get_current_user
from app.models.bookings import Booking, BookingStatus
from app.models.users import User
from app.schemas.booking import BookingOut, BookingUpdate, EditQuoteOut
from app.services import booking_edit
from app.services.cache import invalidate_booking_cache, invalidate_contract_cache, invalidate_invoice_cache
from ._helpers import get_authorized_booking_async
# ✅ MILESTONE 2: shared tenant-scoped driver validator (defined in create)
from .management_create import validate_driver_assignment
# ✅ NEW: Activity Logger for booking updates/archives
from app.services.activity_logs.booking import BookingActivityLogger

router = APIRouter()


async def _reload_full(db: AsyncSession, booking_id: int) -> Booking:
    """✅ Eager re-fetch: loaded relationships = rich log summaries + safe serialization."""
    stmt = select(Booking).options(
        selectinload(Booking.client),
        selectinload(Booking.vehicle),
        selectinload(Booking.driver),
    ).where(Booking.id == booking_id)
    return (await db.execute(stmt)).scalars().first()


async def _edit_input(db: AsyncSession, booking: Booking, payload: BookingUpdate) -> dict:
    """The fields sent, without the two choices. A newly picked driver must be assignable."""
    data = payload.model_dump(exclude_unset=True, exclude={"use_new_rate", "refund"})
    driver_id = data.get("driver_id")
    if driver_id is not None and driver_id != booking.driver_id:
        await validate_driver_assignment(db, booking.tenant_id, driver_id)
    return data


@router.post("/{booking_id}/edit/quote", response_model=EditQuoteOut)
@limiter.limit("60/minute")
async def quote_booking_edit(
    request: Request,
    booking_id: int,
    booking_update: BookingUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """What this edit would do to the price, the money and the contract. Saves nothing."""
    booking = await get_authorized_booking_async(booking_id, current_user, db)
    data = await _edit_input(db, booking, booking_update)
    return await booking_edit.quote_edit(db, booking, data, use_new_rate=booking_update.use_new_rate)


@router.patch("/{booking_id}", response_model=BookingOut)
@limiter.limit("30/minute")
async def update_booking(
    request: Request,
    booking_id: int,
    booking_update: BookingUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Edit a booking. The invoices and contract follow (services/booking_edit.py)."""
    booking = await get_authorized_booking_async(booking_id, current_user, db)
    data = await _edit_input(db, booking, booking_update)
    changed = await booking_edit.apply_edit(
        db, booking, data, user=current_user,
        use_new_rate=booking_update.use_new_rate, refund=booking_update.refund,
    )
    if changed:
        await invalidate_booking_cache(booking.tenant_id)
        await invalidate_invoice_cache(booking.tenant_id)
        await invalidate_contract_cache(booking.tenant_id)
    return await _reload_full(db, booking.id)


@router.post("/{booking_id}/archive", response_model=BookingOut)
@limiter.limit("10/minute")
async def archive_booking(
    request: Request,
    booking_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    booking = await get_authorized_booking_async(booking_id, current_user, db)

    if booking.status == BookingStatus.active:
        raise BadRequestError(
            title="Active Booking Can't Be Archived",
            message="This booking is active and cannot be archived. Complete or cancel it first.",
        )
    if booking.is_archived:
        raise BadRequestError(
            title="Already Archived",
            message="This booking is already archived.",
        )

    booking.is_archived = True
    booking.archived_at = datetime.now(timezone.utc)
    await db.commit()

    booking_full = await _reload_full(db, booking.id)

    await invalidate_booking_cache(current_user.tenant_id)

    # ✅ NEW: Log booking archive event
    try:
        await BookingActivityLogger.on_archived(
            db=db,
            tenant_id=current_user.tenant_id,
            user_id=current_user.id,
            booking=booking_full,
        )
    except Exception as e:
        print(f"⚠️ Warning: Failed to log booking archive: {e}")

    # ✅ CRITICAL: persist the flushed activity log
    await db.commit()

    return booking_full


@router.post("/{booking_id}/restore", response_model=BookingOut)
@limiter.limit("10/minute")
async def restore_booking(
    request: Request,
    booking_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    booking = await get_authorized_booking_async(booking_id, current_user, db)

    if not booking.is_archived:
        raise BadRequestError(
            title="Nothing to Restore",
            message="This booking is not archived, so there is nothing to restore.",
        )

    booking.is_archived = False
    booking.archived_at = None
    await db.commit()

    booking_full = await _reload_full(db, booking.id)

    await invalidate_booking_cache(current_user.tenant_id)

    # ✅ NEW: Log booking restore event
    try:
        await BookingActivityLogger.on_restored(
            db=db,
            tenant_id=current_user.tenant_id,
            user_id=current_user.id,
            booking=booking_full,
        )
    except Exception as e:
        print(f"⚠️ Warning: Failed to log booking restore: {e}")

    # ✅ CRITICAL: persist the flushed activity log
    await db.commit()

    return booking_full


@router.delete("/{booking_id}", status_code=status.HTTP_204_NO_CONTENT)
@limiter.limit("10/minute")
async def delete_booking(
    request: Request,
    booking_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    booking = await get_authorized_booking_async(booking_id, current_user, db)

    if booking.status == BookingStatus.active:
        raise BadRequestError(
            title="Active Booking Can't Be Deleted",
            message="This booking is active and cannot be deleted. Complete or cancel it first.",
        )

    try:
        await db.delete(booking)
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise BadRequestError(
            title="Booking Has Linked Records",
            message="This booking has invoices or contracts and cannot be deleted. Archive it instead.",
        )

    await invalidate_booking_cache(current_user.tenant_id)
