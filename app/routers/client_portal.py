# app/routers/client_portal.py
"""
✅ CLIENT PORTAL — self-service endpoints.

SECURITY MODEL
  * Every endpoint depends on get_current_client (client JWT only).
  * Every query is scoped to the authenticated client's id AND tenant_id,
    both taken from the verified token/DB row — never from request input.
  * Responses use portal-only schemas (no staff/internal fields, no driver PII).
  * "Not yours" and "doesn't exist" return the same 404 (no ID probing).

Mounted at /api/v1/clients/me/...
"""
from datetime import datetime
from decimal import Decimal
from typing import Optional

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.errors import NotFoundError
from app.core.limiter import limiter
from app.db.database import get_db
from app.dependencies.auth import get_current_client
from app.models.bookings import Booking, BookingStatus
from app.models.clients import Client
from app.schemas.pagination import PaginatedResponse, paginate_items

router = APIRouter(prefix="/clients/me", tags=["client-portal"])


# ─── PORTAL-SAFE SCHEMAS ─────────────────────────────────────────────────────

class PortalBookingDriver(BaseModel):
    """Name + phone only. No ID/licence numbers, no internal IDs."""
    full_name: str
    phone: Optional[str] = None


class PortalBookingOut(BaseModel):
    id: int
    booking_number: Optional[str] = None
    client_id: int
    status: BookingStatus
    service_type: str

    vehicle_name: Optional[str] = None
    vehicle_plate: Optional[str] = None

    destination: Optional[str] = None
    pickup_location: Optional[str] = None
    return_location: Optional[str] = None

    start_date: datetime
    end_date: datetime
    pickup_at: Optional[datetime] = None
    scheduled_return_at: Optional[datetime] = None
    actual_return_at: Optional[datetime] = None

    currency_code: str
    daily_rate: Optional[Decimal] = None
    billable_days: Optional[int] = None
    total_amount: Decimal
    toll_fees: Decimal = Decimal("0")
    parking_fees: Decimal = Decimal("0")
    delivery_fee: Decimal = Decimal("0")

    cancellation_reason: Optional[str] = None
    cancelled_at: Optional[datetime] = None

    driver: Optional[PortalBookingDriver] = None
    created_at: datetime


# ─── HELPERS ─────────────────────────────────────────────────────────────────

def _client_bookings_query(client: Client):
    """Base query: ONLY this client's bookings inside THEIR tenant."""
    return (
        select(Booking)
        .options(selectinload(Booking.vehicle), selectinload(Booking.driver))
        .where(
            Booking.client_id == client.id,
            Booking.tenant_id == client.tenant_id,
            Booking.is_archived == False,  # noqa: E712
        )
    )


def _to_portal_booking(b: Booking) -> PortalBookingOut:
    vehicle = b.vehicle
    driver = b.driver

    portal_driver: Optional[PortalBookingDriver] = None
    if driver is not None:
        portal_driver = PortalBookingDriver(full_name=driver.full_name, phone=driver.phone)
    elif b.client_provided_driver and b.client_driver_name:
        portal_driver = PortalBookingDriver(
            full_name=b.client_driver_name, phone=b.client_driver_phone
        )

    return PortalBookingOut(
        id=b.id,
        booking_number=b.booking_number,
        client_id=b.client_id,
        status=b.status,
        service_type=b.service_type,
        vehicle_name=f"{vehicle.make} {vehicle.model}" if vehicle else None,
        vehicle_plate=vehicle.plate_number if vehicle else None,
        destination=b.destination,
        pickup_location=b.pickup_location,
        return_location=b.return_location,
        start_date=b.start_date,
        end_date=b.end_date,
        pickup_at=b.pickup_at,
        scheduled_return_at=b.scheduled_return_at,
        actual_return_at=b.actual_return_at,
        currency_code=b.currency_code,
        daily_rate=b.daily_rate,
        billable_days=b.billable_days,
        total_amount=b.total_amount,
        toll_fees=b.toll_fees or Decimal("0"),
        parking_fees=b.parking_fees or Decimal("0"),
        delivery_fee=b.delivery_fee or Decimal("0"),
        cancellation_reason=b.cancellation_reason,
        cancelled_at=b.cancelled_at,
        driver=portal_driver,
        created_at=b.created_at,
    )


# ─── BOOKINGS (READ-ONLY) ────────────────────────────────────────────────────

@router.get("/bookings", response_model=PaginatedResponse[PortalBookingOut])
@limiter.limit("60/minute")
async def list_my_bookings(
    request: Request,
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
    db: AsyncSession = Depends(get_db),
    current_client: Client = Depends(get_current_client),
):
    """The logged-in client's own bookings, newest trip first."""
    stmt = _client_bookings_query(current_client).order_by(Booking.start_date.desc())
    bookings = (await db.execute(stmt)).scalars().unique().all()
    items = [_to_portal_booking(b) for b in bookings]
    return paginate_items(items, total=len(items), page=page, page_size=page_size)


@router.get("/bookings/{booking_id}", response_model=PortalBookingOut)
@limiter.limit("60/minute")
async def get_my_booking(
    request: Request,
    booking_id: int,
    db: AsyncSession = Depends(get_db),
    current_client: Client = Depends(get_current_client),
):
    """One booking — only if it belongs to the logged-in client."""
    stmt = _client_bookings_query(current_client).where(Booking.id == booking_id)
    booking = (await db.execute(stmt)).scalars().unique().first()
    if booking is None:
        raise NotFoundError(
            title="Booking Not Found",
            message="We couldn't find this booking.",
        )
    return _to_portal_booking(booking)
