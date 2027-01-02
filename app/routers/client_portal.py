# app/routers/client_portal.py
"""
✅ CLIENT PORTAL — self-service endpoints.

SECURITY MODEL
  * Every endpoint depends on get_current_client (client JWT only).
  * Every query is scoped to the authenticated client's id AND tenant_id,
    both taken from the verified token/DB row — never from request input.
  * Responses use portal-only schemas (no staff/internal fields).
  * "Not yours" and "doesn't exist" return the same 404 (no ID probing).
  * Writes are strict allow-lists (extra fields are rejected with 422).
  * Identity clashes return ONE generic message — never reveal who holds a
    phone / ID / licence number.

Mounted at /api/v1/clients/me/...
"""
import logging
import secrets
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Optional

from fastapi import APIRouter, BackgroundTasks, Depends, Query, Request, Response, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.standard_text import tax_pin
from app.core.brand import app_url
from app.core.config import get_settings
from app.core.errors import BadRequestError, ConflictError, NotFoundError
from app.core.limiter import limiter
from app.core.phone import check_phone, require_phone
from app.db.database import get_db
from app.dependencies.auth import get_current_client
from app.companies.payer import is_company_trip, payer
from app.models.bookings import Booking, BookingStatus
from app.models.clients import Client, ClientStatus, ClientVerificationStatus, IdType
from app.routers.files import SIGNED_URL_TTL_SECONDS, signed_link_for_own_file
from app.models.drivers import (
    Driver,
    DriverEmploymentType,
    DriverPayMode,
    DriverStatus,
    DriverVerificationStatus,
)
from app.schemas.driver import DriverBase
from app.schemas.pagination import PaginatedResponse, paginate_items
from app.services.cache import invalidate_client_cache
from app.services import client_login_codes as login_codes
from app.services._email.agency import agency_for_email
from app.services._email.client_portal import send_client_email_change_code
from app.services.client_identity import (
    collect_driver_identity_conflicts,
    compute_risk_flags,
)

logger = logging.getLogger(__name__)
settings = get_settings()
router = APIRouter(prefix="/clients/me", tags=["client-portal"])

MAX_DRIVERS_PER_CLIENT = 10
VERIFICATION_LINK_HOURS = 72
_BLOCKING_BOOKING_STATUSES = [
    BookingStatus.pending,
    BookingStatus.confirmed,
    BookingStatus.active,
]

_DRIVER_UNAVAILABLE = ConflictError(
    title="Details Unavailable",
    message="These driver details can't be used. Check them and try again, or contact your agency.",
)


def _driver_unavailable() -> ConflictError:
    return ConflictError(
        title="Details Unavailable",
        message="These driver details can't be used. Check them and try again, or contact your agency.",
    )


# ─── PORTAL-SAFE SCHEMAS: CLIENT ─────────────────────────────────────────────

class PortalClientOut(BaseModel):
    """What a client may see about THEMSELVES. No risk flags, no review notes,
    no licence/driver details, no document images."""
    id: int
    tenant_id: int

    first_name: Optional[str] = None
    last_name: Optional[str] = None
    full_name: Optional[str] = None
    email: Optional[EmailStr] = None
    phone: Optional[str] = None

    id_type: Optional[IdType] = None
    id_number: Optional[str] = None

    driving_arrangement: Optional[str] = None
    status: Optional[ClientStatus] = None
    verification_status: Optional[ClientVerificationStatus] = None

    tax_pin: Optional[str] = None
    residential_address: Optional[str] = None
    work_address: Optional[str] = None
    next_of_kin_name: Optional[str] = None
    next_of_kin_phone: Optional[str] = None
    avatar_image: Optional[str] = None

    is_portal_user: bool = False
    last_login_at: Optional[datetime] = None
    created_at: Optional[datetime] = None

    model_config = ConfigDict(from_attributes=True)


class PortalProfileUpdate(BaseModel):
    """Strict allow-list of self-editable fields.

    Name, phone, ID number and driving licence are deliberately absent:
    extra="forbid" turns any attempt to send them into a 422.
    """
    model_config = ConfigDict(extra="forbid")

    email: Optional[EmailStr] = None
    residential_address: Optional[str] = Field(default=None, max_length=500)
    work_address: Optional[str] = Field(default=None, max_length=500)
    next_of_kin_name: Optional[str] = Field(default=None, max_length=255)
    next_of_kin_phone: Optional[str] = Field(default=None, max_length=50)
    # Their own KRA PIN (or foreign tax ID), for invoices and receipts.
    tax_pin: Optional[str] = Field(default=None, max_length=20)

    @field_validator("*", mode="before")
    @classmethod
    def _blank_to_none(cls, v):
        if isinstance(v, str):
            v = v.strip()
            return v or None
        return v

    @field_validator("tax_pin", mode="before")
    @classmethod
    def _clean_tax_pin(cls, v):
        return tax_pin(v) if isinstance(v, str) else v

    @field_validator("next_of_kin_phone")
    @classmethod
    def _check_phones(cls, v):
        return check_phone(v)


# ─── PORTAL-SAFE SCHEMAS: DRIVERS ────────────────────────────────────────────

def _mask(value: Optional[str]) -> Optional[str]:
    if not value:
        return None
    return "***" + value[-4:] if len(value) > 4 else "****"


class PortalDriverOut(BaseModel):
    """A client's OWN driver. ID/licence numbers masked; no pay, no internal
    keys, no agency-side fields."""
    id: int
    full_name: str
    phone: str
    email: Optional[str] = None
    id_number_masked: Optional[str] = None
    dl_number_masked: Optional[str] = None
    dl_expiry: Optional[date] = None
    dl_issued_date: Optional[date] = None
    verification_status: DriverVerificationStatus
    rejection_notes: Optional[str] = None  # agency's reason, so the client can fix & retry
    has_id_photo: bool = False
    has_dl_photo: bool = False
    has_selfie: bool = False
    created_at: datetime


class PortalDriverCreate(DriverBase):
    """Reuses DriverBase validation (name/phone/ID/licence rules) but forbids
    every other field — no pay, status, employment type or client_id."""
    model_config = ConfigDict(extra="forbid")

    @field_validator("email", mode="before")
    @classmethod
    def _blank_email(cls, v):
        if isinstance(v, str):
            v = v.strip()
            return v or None
        return v


class PortalDriverUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    full_name: Optional[str] = Field(default=None, min_length=2, max_length=150)
    phone: Optional[str] = Field(default=None, max_length=30)
    email: Optional[str] = Field(default=None, max_length=150)
    id_number: Optional[str] = Field(default=None, min_length=4, max_length=50)
    dl_number: Optional[str] = Field(default=None, min_length=4, max_length=50)
    dl_expiry: Optional[date] = None
    dl_issued_date: Optional[date] = None

    @field_validator("full_name")
    @classmethod
    def _name(cls, v):
        return " ".join(v.split()) if v else v

    @field_validator("phone")
    @classmethod
    def _phone(cls, v):
        return None if v is None else require_phone(v)

    @field_validator("id_number", "dl_number")
    @classmethod
    def _doc(cls, v):
        return v.strip().upper() if v else v

    @field_validator("email", mode="before")
    @classmethod
    def _email(cls, v):
        if isinstance(v, str):
            v = v.strip()
            return v or None
        return v

    @field_validator("dl_expiry")
    @classmethod
    def _expiry(cls, v):
        if v is not None and v <= date.today():
            raise ValueError("Driver's license expiry must be a future date")
        return v

    @field_validator("dl_issued_date")
    @classmethod
    def _issued(cls, v):
        if v is not None and v >= date.today():
            raise ValueError("Driver's license issue date must be in the past")
        return v


class PortalVerificationLinkOut(BaseModel):
    verification_link: str
    expires_at: datetime


# ─── PORTAL-SAFE SCHEMAS: BOOKINGS ───────────────────────────────────────────

class PortalBookingDriver(BaseModel):
    """Name + phone only. No ID/licence numbers, no internal IDs."""
    full_name: str
    phone: Optional[str] = None


class PortalPaidBack(BaseModel):
    amount: Decimal
    paid_at: datetime
    method: Optional[str] = None
    reference: Optional[str] = None
    reason: Optional[str] = None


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
    # A chauffeur booking priced per day: the driver's fee per day (daily_rate is the car's).
    driver_fee_per_day: Optional[Decimal] = None
    # A company pays for this trip: its name, and every amount below stays empty.
    paid_by: Optional[str] = None
    total_amount: Optional[Decimal] = None
    # What the client is charged for it after any discount (no deposit), and that
    # discount: from its invoices (booking_money). None: the figures couldn't be read.
    amount_charged: Optional[Decimal] = None
    discount_amount: Decimal = Decimal("0")
    # What an agreed total added to (or took off) the booking's own price.
    price_change: Decimal = Decimal("0")
    toll_fees: Decimal = Decimal("0")
    parking_fees: Decimal = Decimal("0")
    delivery_fee: Decimal = Decimal("0")

    cancellation_reason: Optional[str] = None
    cancelled_at: Optional[datetime] = None

    driver: Optional[PortalBookingDriver] = None
    created_at: datetime
    # Money that went back to the client on this booking, oldest first (one booking only).
    paid_back: list[PortalPaidBack] = []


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


async def _money(db: AsyncSession, bookings) -> dict:
    """The client's charge for each booking, as the agency sees it. A failure leaves
    the old total showing rather than failing the page."""
    from app.services.booking_money import money_for_bookings

    try:
        async with db.begin_nested():
            return await money_for_bookings(db, list(bookings))
    except Exception:
        logger.exception("Working out the money for the client's bookings failed")
        return {}


def _driver_fee_per_day(b: Booking) -> Optional[Decimal]:
    """The agreed driver fee of a per-day chauffeur booking (services/chauffeur.py), else None."""
    from app.services import chauffeur

    r = chauffeur.rates(b.service_details) if b.service_type == "pro_driver" else None
    return r.driver if r is not None else None


def _to_portal_booking(b: Booking, money=None) -> PortalBookingOut:
    vehicle = b.vehicle
    driver = b.driver

    portal_driver: Optional[PortalBookingDriver] = None
    if driver is not None:
        portal_driver = PortalBookingDriver(full_name=driver.full_name, phone=driver.phone)
    elif b.client_provided_driver and b.client_driver_name:
        portal_driver = PortalBookingDriver(
            full_name=b.client_driver_name, phone=b.client_driver_phone
        )

    out = PortalBookingOut(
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
        driver_fee_per_day=_driver_fee_per_day(b),
        total_amount=b.total_amount,
        amount_charged=money.booking_charged if money else None,
        discount_amount=money.discount if money else Decimal("0"),
        price_change=money.price_change if money else Decimal("0"),
        toll_fees=b.toll_fees or Decimal("0"),
        parking_fees=b.parking_fees or Decimal("0"),
        delivery_fee=b.delivery_fee or Decimal("0"),
        cancellation_reason=b.cancellation_reason,
        cancelled_at=b.cancelled_at,
        driver=portal_driver,
        created_at=b.created_at,
    )
    return _without_money(out, b) if is_company_trip(b) else out


# The amounts a staff driver never sees on a trip their company pays for (user decision 2027-01-02).
_MONEY_FIELDS = ("daily_rate", "driver_fee_per_day", "total_amount", "amount_charged", "discount_amount",
                 "price_change", "toll_fees", "parking_fees", "delivery_fee", "paid_back")


def _without_money(out: PortalBookingOut, b: Booking) -> PortalBookingOut:
    blank = {f: PortalBookingOut.model_fields[f].get_default(call_default_factory=True) for f in _MONEY_FIELDS}
    return out.model_copy(update={**blank, "paid_by": payer(b, None).name})


def _my_drivers_query(client: Client):
    """Base query: ONLY this client's own, non-archived drivers in THEIR tenant."""
    return select(Driver).where(
        Driver.client_id == client.id,
        Driver.tenant_id == client.tenant_id,
        Driver.is_archived == False,  # noqa: E712
    )


async def _get_my_driver(db: AsyncSession, client: Client, driver_id: int) -> Driver:
    driver = (
        await db.execute(_my_drivers_query(client).where(Driver.id == driver_id))
    ).scalars().first()
    if driver is None:
        raise NotFoundError(title="Driver Not Found", message="We couldn't find this driver.")
    return driver


def _to_portal_driver(d: Driver) -> PortalDriverOut:
    return PortalDriverOut(
        id=d.id,
        full_name=d.full_name,
        phone=d.phone,
        email=d.email,
        id_number_masked=_mask(d.id_number),
        dl_number_masked=_mask(d.dl_number),
        dl_expiry=d.dl_expiry,
        dl_issued_date=d.dl_issued_date,
        verification_status=DriverVerificationStatus(d.verification_status),
        rejection_notes=d.rejection_notes,
        has_id_photo=bool(d.id_front_key),
        has_dl_photo=bool(d.dl_photo_key),
        has_selfie=bool(d.selfie_with_id_key),
        created_at=d.created_at,
    )


# ─── SIGN OUT ────────────────────────────────────────────────────────────────

@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT)
@limiter.limit("20/minute")
async def sign_out_everywhere(
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_client: Client = Depends(get_current_client),
):
    """Signs the client out of the portal on every device: older passes stop working at once."""
    current_client.sessions_valid_from = datetime.now(timezone.utc)
    await db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# ─── PROFILE ─────────────────────────────────────────────────────────────────

@router.get("", response_model=PortalClientOut)
@limiter.limit("60/minute")
async def get_my_profile(
    request: Request,
    current_client: Client = Depends(get_current_client),
):
    """The logged-in client's own profile (portal-safe fields only).

    Registered before the staff `clients` router, so this replaces the
    staff-shaped GET /clients/me that leaked internal flags.
    """
    return PortalClientOut.model_validate(current_client)


@router.patch("", response_model=PortalClientOut)
@limiter.limit("20/minute")
async def update_my_profile(
    request: Request,
    payload: PortalProfileUpdate,
    db: AsyncSession = Depends(get_db),
    current_client: Client = Depends(get_current_client),
):
    """Update the fields a client is allowed to change themselves.

    Anything sensitive (name, phone, ID number, licence) must be changed
    through the agency.
    """
    updates = payload.model_dump(exclude_unset=True)
    if not updates:
        return PortalClientOut.model_validate(current_client)

    # Email: a NEW address is only saved through the code flow
    # (POST /clients/me/email/code → /confirm), so it is proven to belong to
    # this client. Sending the current address unchanged, or clearing it, is fine.
    if "email" in updates:
        new_email = updates["email"]
        if new_email:
            new_email = new_email.lower()
            if new_email != (current_client.email or "").lower():
                raise BadRequestError(
                    title="Confirm Your Email",
                    message="To add or change your email, confirm it with the code we send to that address.",
                    field_errors={"email": "Confirm this address with a code first"},
                )
            updates["email"] = new_email

    for field, value in updates.items():
        setattr(current_client, field, value)

    # Same rule the staff update applies: next-of-kin changes re-run risk flags.
    if "next_of_kin_phone" in updates:
        is_flagged, flag_notes = await compute_risk_flags(
            db,
            current_client.tenant_id,
            own_phone=current_client.phone,
            next_of_kin_phone=current_client.next_of_kin_phone,
            exclude_client_id=current_client.id,
        )
        current_client.is_flagged = is_flagged
        current_client.flag_notes = flag_notes

    client_out = PortalClientOut.model_validate(current_client)
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise ConflictError(
            title="Email Unavailable",
            message="This email can't be used. Try a different one, or contact your agency.",
        )

    await invalidate_client_cache(current_client.tenant_id)
    return client_out


class EmailChangeStart(BaseModel):
    model_config = ConfigDict(extra="forbid")
    email: EmailStr


class EmailChangeConfirm(BaseModel):
    model_config = ConfigDict(extra="forbid")
    code: str = Field(..., pattern=r"^\s*\d{6}\s*$")


@router.get("/photo/signed")
@limiter.limit("60/minute")
async def my_photo_signed_link(
    request: Request,
    current_client: Client = Depends(get_current_client),
):
    """A short-lived link to the client's own photo. The general /files signing is
    staff-only, and the portal reads its 401 as "signed out", so the profile page
    uses this instead. Only ever the photo on this client's own record."""
    signed = signed_link_for_own_file(current_client.avatar_image, current_client.tenant_id)
    if not signed:
        raise NotFoundError(title="No Photo", message="There is no photo to show.")
    return JSONResponse(
        content={"url": signed, "ttl_seconds": SIGNED_URL_TTL_SECONDS},
        headers={"Cache-Control": "no-store, no-cache, must-revalidate, private", "Pragma": "no-cache"},
    )


@router.post("/email/code", status_code=status.HTTP_200_OK)
@limiter.limit("5/minute")
async def send_email_change_code(
    request: Request,
    payload: EmailChangeStart,
    background: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
    current_client: Client = Depends(get_current_client),
):
    """Email a code to the NEW address. Nothing is saved yet."""
    item = await login_codes.start_email_change(db, current_client, payload.email)
    agency = await agency_for_email(db, current_client.tenant_id)
    background.add_task(
        send_client_email_change_code, item.email, item.code, login_codes.CODE_TTL_MINUTES, agency
    )
    return {
        "type": "success",
        "title": "Code Sent",
        "message": f"We've sent a 6-digit code to {item.email}. It expires in {login_codes.CODE_TTL_MINUTES} minutes.",
        "email": item.email,
    }


@router.post("/email/confirm", response_model=PortalClientOut)
@limiter.limit("10/minute")
async def confirm_email_change(
    request: Request,
    payload: EmailChangeConfirm,
    db: AsyncSession = Depends(get_db),
    current_client: Client = Depends(get_current_client),
):
    """Save the new address once its code is entered."""
    new_email = await login_codes.confirm_email_change(db, current_client, payload.code.strip())
    current_client.email = new_email
    client_out = PortalClientOut.model_validate(current_client)
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise ConflictError(
            title="Email Unavailable",
            message="This email can't be used. Try a different one, or contact your agency.",
        )
    await invalidate_client_cache(current_client.tenant_id)
    return client_out


# ─── MY DRIVERS ──────────────────────────────────────────────────────────────

@router.get("/drivers", response_model=list[PortalDriverOut])
@limiter.limit("60/minute")
async def list_my_drivers(
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_client: Client = Depends(get_current_client),
):
    """The logged-in client's own drivers (and only theirs)."""
    drivers = (
        await db.execute(_my_drivers_query(current_client).order_by(Driver.created_at.desc()))
    ).scalars().all()
    return [_to_portal_driver(d) for d in drivers]


@router.post("/drivers", response_model=PortalDriverOut, status_code=status.HTTP_201_CREATED)
@limiter.limit("10/minute")
async def create_my_driver(
    request: Request,
    payload: PortalDriverCreate,
    db: AsyncSession = Depends(get_db),
    current_client: Client = Depends(get_current_client),
):
    """Add a personal driver. Starts unverified; the agency vets it later."""
    active_count = (
        await db.execute(
            select(func.count()).select_from(_my_drivers_query(current_client).subquery())
        )
    ).scalar_one()
    if active_count >= MAX_DRIVERS_PER_CLIENT:
        raise BadRequestError(
            title="Driver Limit Reached",
            message=f"You can have up to {MAX_DRIVERS_PER_CLIENT} drivers. Remove one before adding another.",
        )

    conflicts = await collect_driver_identity_conflicts(
        db,
        current_client.tenant_id,
        phone=payload.phone,
        id_number=payload.id_number,
        dl_number=payload.dl_number,
    )
    if conflicts:
        raise _driver_unavailable()

    driver = Driver(
        **payload.model_dump(),
        tenant_id=current_client.tenant_id,
        client_id=current_client.id,
        employment_type=DriverEmploymentType.client.value,
        status=DriverStatus.available.value,
        pay_mode=DriverPayMode.commission.value,
        verification_status=DriverVerificationStatus.unverified.value,
    )
    db.add(driver)
    try:
        await db.flush()
        driver_out = _to_portal_driver(driver)
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise _driver_unavailable()

    return driver_out


@router.get("/drivers/{driver_id}", response_model=PortalDriverOut)
@limiter.limit("60/minute")
async def get_my_driver(
    request: Request,
    driver_id: int,
    db: AsyncSession = Depends(get_db),
    current_client: Client = Depends(get_current_client),
):
    return _to_portal_driver(await _get_my_driver(db, current_client, driver_id))


@router.patch("/drivers/{driver_id}", response_model=PortalDriverOut)
@limiter.limit("20/minute")
async def update_my_driver(
    request: Request,
    driver_id: int,
    payload: PortalDriverUpdate,
    db: AsyncSession = Depends(get_db),
    current_client: Client = Depends(get_current_client),
):
    """Edit one of the client's own drivers.

    Under review / verified drivers: identity details are locked (only the
    email may change) — the agency must change those.
    Otherwise: changing name / ID / licence number clears old documents and
    selfie and resets verification (they no longer match the new identity).
    """
    driver = await _get_my_driver(db, current_client, driver_id)
    updates = payload.model_dump(exclude_unset=True)

    # Required columns can't be cleared.
    for required in ("full_name", "phone", "id_number", "dl_number"):
        if required in updates and updates[required] is None:
            updates.pop(required)

    changed = {k: v for k, v in updates.items() if v != getattr(driver, k)}
    if not changed:
        return _to_portal_driver(driver)

    identity_fields = {"full_name", "phone", "id_number", "dl_number", "dl_expiry", "dl_issued_date"}
    is_locked = driver.verification_status in (
        DriverVerificationStatus.under_review.value,
        DriverVerificationStatus.verified.value,
    )
    if is_locked and (identity_fields & changed.keys()):
        raise BadRequestError(
            title="Driver Details Locked",
            message="This driver is under review or already verified. Contact your agency to change their identity details.",
        )

    if {"phone", "id_number", "dl_number"} & changed.keys():
        conflicts = await collect_driver_identity_conflicts(
            db,
            current_client.tenant_id,
            phone=changed.get("phone"),
            id_number=changed.get("id_number"),
            dl_number=changed.get("dl_number"),
            exclude_driver_id=driver.id,
        )
        if conflicts:
            raise _driver_unavailable()

    for field, value in changed.items():
        setattr(driver, field, value)

    # Identity moved → old evidence no longer matches this person.
    if {"full_name", "id_number", "dl_number"} & changed.keys():
        driver.id_front_key = None
        driver.id_back_key = None
        driver.dl_photo_key = None
        driver.selfie_with_id_key = None
        driver.verification_status = DriverVerificationStatus.unverified.value
        driver.verification_token = None
        driver.verification_expires_at = None
        driver.rejection_notes = None

    try:
        await db.flush()
        driver_out = _to_portal_driver(driver)
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise _driver_unavailable()

    return driver_out


@router.delete("/drivers/{driver_id}", status_code=status.HTTP_204_NO_CONTENT)
@limiter.limit("10/minute")
async def remove_my_driver(
    request: Request,
    driver_id: int,
    db: AsyncSession = Depends(get_db),
    current_client: Client = Depends(get_current_client),
):
    """Remove a driver (archived, not deleted — history stays with the agency)."""
    driver = await _get_my_driver(db, current_client, driver_id)

    live_booking = (
        await db.execute(
            select(Booking.id).where(
                Booking.tenant_id == current_client.tenant_id,
                Booking.driver_id == driver.id,
                Booking.status.in_(_BLOCKING_BOOKING_STATUSES),
            )
        )
    ).first()
    if live_booking:
        raise BadRequestError(
            title="Driver In Use",
            message="This driver is on an upcoming or active booking and can't be removed yet.",
        )

    driver.is_archived = True
    driver.archived_at = datetime.now(timezone.utc)
    driver.verification_token = None
    driver.verification_expires_at = None
    await db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/drivers/{driver_id}/request-verification", response_model=PortalVerificationLinkOut)
@limiter.limit("5/minute")
async def request_my_driver_verification(
    request: Request,
    driver_id: int,
    db: AsyncSession = Depends(get_db),
    current_client: Client = Depends(get_current_client),
):
    """Create the 72-hour link the DRIVER opens to take the ID selfie and submit.
    After they submit, the driver appears in the agency's review queue."""
    driver = await _get_my_driver(db, current_client, driver_id)

    if driver.verification_status == DriverVerificationStatus.verified.value:
        raise BadRequestError(title="Already Verified", message="This driver is already verified.")
    if driver.verification_status == DriverVerificationStatus.under_review.value:
        raise BadRequestError(
            title="Under Review",
            message="This driver has already been submitted and is waiting for your agency to review.",
        )

    token = secrets.token_urlsafe(32)
    expires_at = datetime.now(timezone.utc) + timedelta(hours=VERIFICATION_LINK_HOURS)
    driver.verification_token = token
    driver.verification_expires_at = expires_at
    driver.verification_status = DriverVerificationStatus.sent.value
    driver.rejection_notes = None
    await db.commit()

    link = app_url(f"/vetting/{token}")
    return PortalVerificationLinkOut(verification_link=link, expires_at=expires_at)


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
    money = await _money(db, bookings)
    items = [_to_portal_booking(b, money.get(b.id)) for b in bookings]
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
    out = _to_portal_booking(booking, (await _money(db, [booking])).get(booking.id))
    if is_company_trip(booking):
        return out
    from app.models.refunds import Refund, RefundKind, RefundStatus

    refunds = (
        await db.execute(
            select(Refund)
            .where(
                Refund.booking_id == booking.id,
                Refund.tenant_id == booking.tenant_id,
                Refund.kind == RefundKind.paid,
                Refund.status == RefundStatus.completed,
            )
            .order_by(Refund.paid_at, Refund.id)
        )
    ).scalars().all()
    out.paid_back = [
        PortalPaidBack(
            amount=r.amount,
            paid_at=r.paid_at,
            method=getattr(r.method, "value", r.method),
            reference=r.reference,
            reason=r.reason,
        )
        for r in refunds
    ]
    return out
