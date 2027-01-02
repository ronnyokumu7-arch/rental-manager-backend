"""
✅ BOOKING FACTORY — single source of truth for schedule, pricing, and changes.

Modes:
  - quote_new    : dry-run pricing for a new booking (no writes)
  - create       : commit mode for a direct operator-created booking
  - quote_change : dry-run extend / reduce / reschedule with delta (no writes)
  - apply_change : commit mode for changes (recompute-diff, invoice sync, log)

Pricing is ALWAYS `vehicle rate × billable days` via the pure engines.
Changes use recompute-and-diff: delta = quote(new) − quote(old), applied on
top of the current total so manual adjustments are never erased.
Day-only changes are exact: ceil is additive over whole days.
✅ BUSINESS RULE: extensions/reductions are by whole days ONLY (return clock
   time must stay the same). Hourly changes are a future bridge.

✅ UNIFIED DRIVER MODEL:
  - Client drivers (employment_type='client') are validated against the booking's client_id.
  - Client drivers generate zero driver-payout logic (fees are bypassed).

✅ ERROR SYSTEM: all failures raise typed AppException subclasses
   (app.core.errors) → backend-owned titles/messages/actions, frontend only displays.
"""
from datetime import datetime
from decimal import Decimal
from typing import Any, Dict, Optional

from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.companies import booking as company_trips
from app.core import timeutils
from app.core.db_locks import hold, hold_car
from app.core.errors import (
    BadRequestError,
    ConflictError,
    NotFoundError,
    ValidationFailedError,
)
from app.models.bookings import Booking, BookingStatus
from app.models.clients import Client, ClientStatus
from app.models.contracts import ContractStatus
from app.models.drivers import Driver, DriverStatus, DriverEmploymentType
from app.models.invoices import Invoice, InvoiceStatus
from app.models.users import User
from app.models.vehicles import Vehicle, VehicleStatus
from app.schemas.booking import BookingCreate
from app.services.activity_log import ActivityLogService
from app.partners.trips import sync_trip
from app.services.booking_tasks import BookingTaskService
from app.services.cache import invalidate_booking_cache, invalidate_invoice_cache, invalidate_vehicle_cache
from app.services.number_generator import generate_booking_number
from app.services.contracts import ensure_contract_for_booking
from app.services.invoices import (
    OPEN_INVOICE_STATUSES,
    ensure_invoice_for_booking,
    match_invoices_to_change,
)
from app.services.booking_money import booking_money
from app.services import contract_versions
from app.services.refund_decisions import check_choice, keep_overpaid
from app.services.pricing_airport import quote_airport_transfer
from app.services.pricing_selfdrive import quote_selfdrive
from app.services.pricing_wedding import quote_wedding
from app.services.activity_logs.booking import BookingActivityLogger
from app.services.activity_logs.vehicle import VehicleActivityLogger
from app.partners.time_off import assert_no_time_off
from app.services.car_hold import holds_car
from app.services import chauffeur

SELFDRIVE = "selfdrive"
AIRPORT_TRANSFER = "airport_transfer"
WEDDING = "wedding"
PRO_DRIVER = "pro_driver"

IMMUTABLE_STATUSES = {BookingStatus.completed, BookingStatus.cancelled}
LIVE_STATUSES = [BookingStatus.pending, BookingStatus.confirmed, BookingStatus.active]


# =============================================================================
# INTERNAL HELPERS
# =============================================================================
def _lines_payload(quote) -> list:
    return [
        {"description": l.description, "quantity": l.quantity, "amount": l.amount}
        for l in getattr(quote, "lines", [])
    ]


async def _load_vehicle(
    db: AsyncSession, tenant_id: int, vehicle_id: int, *, allow_historical: bool = False,
) -> Vehicle:
    vehicle = (await db.execute(select(Vehicle).where(
        Vehicle.id == vehicle_id, Vehicle.tenant_id == tenant_id,
    ))).scalars().first()
    if not vehicle:
        raise NotFoundError(
            title="Vehicle Not Found",
            message="We couldn't find this vehicle. Refresh the list and try again.",
        )
    # A car on a trip can be booked for later: _assert_vehicle_free checks the dates.
    if not allow_historical and (
        vehicle.status not in (VehicleStatus.available, VehicleStatus.rented) or vehicle.is_archived
    ):
        raise ConflictError(
            title="Vehicle Unavailable",
            message="This vehicle is not available for booking. Choose another available vehicle.",
        )
    return vehicle


async def load_driver_assignment(
    db: AsyncSession, tenant_id: int, driver_id: Optional[int], client_id: Optional[int] = None
) -> Optional[Driver]:
    """
    Tenant-scoped, not archived, not suspended. 
    ✅ UNIFIED MODEL: Enforces client-driver linkage for personal drivers.
    """
    if driver_id is None:
        return None
        
    driver = (await db.execute(select(Driver).where(
        Driver.id == driver_id, Driver.tenant_id == tenant_id,
    ))).scalars().first()
    
    if not driver:
        raise NotFoundError(
            title="Driver Not Found",
            message="We couldn't find this driver. Refresh the list and try again.",
        )
    if driver.is_archived:
        raise BadRequestError(
            title="Driver Archived",
            message="This driver is archived. Choose an active driver instead.",
        )
    if driver.status == DriverStatus.suspended:
        raise ConflictError(
            title="Driver Suspended",
            message="This driver is suspended. Choose an active driver instead.",
        )
        
    # ✅ UNIFIED MODEL: Enforce client-driver linkage
    if driver.client_id is not None:
        if client_id is None or driver.client_id != client_id:
            raise BadRequestError(
                title="Driver Not Linked to Client",
                message="This driver is a personal driver for another client and cannot be assigned to this booking.",
            )
            
    return driver


async def _assert_vehicle_free(
    db: AsyncSession, *, tenant_id: int, vehicle_id: int,
    pickup: datetime, ret: datetime, plate: str,
    exclude_booking_id: Optional[int] = None,
    include_completed: bool = False,
) -> None:
    """Time-exact double-booking prevention (lifted from router; reusable for changes).

    Whoever gets here first holds the car until they save; the next one then sees
    that booking, so two people can't take the same days at the same moment."""
    await hold_car(db, vehicle_id)
    # An unconfirmed booking holds the car only until its pickup time (services/car_hold.py).
    holding = holds_car(timeutils.now_utc())
    if include_completed:
        holding = or_(holding, Booking.status == BookingStatus.completed)
    stmt = select(Booking.id).where(
        Booking.vehicle_id == vehicle_id,
        Booking.tenant_id == tenant_id,
        holding,
        and_(
            func.coalesce(Booking.pickup_at, Booking.start_date) < ret,
            func.coalesce(Booking.scheduled_return_at, Booking.end_date) > pickup,
        ),
    )
    if not include_completed:
        stmt = stmt.where(Booking.is_archived == False)
    if exclude_booking_id is not None:
        stmt = stmt.where(Booking.id != exclude_booking_id)
    if (await db.execute(stmt)).scalars().first():
        raise ConflictError(
            title="Vehicle Already Booked",
            message=f"{plate} is already booked for those dates. Choose another vehicle or adjust the booking dates.",
        )
    # A car that should be back but isn't can't go out again until it is returned.
    now = timeutils.now_utc()
    if pickup < now + timeutils.LATE_CAR_HOLD:
        late = select(Booking.id).where(
            Booking.vehicle_id == vehicle_id,
            Booking.tenant_id == tenant_id,
            Booking.status == BookingStatus.active,
            Booking.is_archived == False,  # noqa: E712
            func.coalesce(Booking.pickup_at, Booking.start_date) < ret,
            func.coalesce(Booking.scheduled_return_at, Booking.end_date) <= now,
        )
        if exclude_booking_id is not None:
            late = late.where(Booking.id != exclude_booking_id)
        if (await db.execute(late)).scalars().first():
            raise ConflictError(
                title="Car Not Back Yet",
                message=f"{plate} is late and hasn't been returned. Return it first, or choose another car or a later pickup.",
            )
    # Days the car's owner (a partner) has off, approved by the agency.
    await assert_no_time_off(db, tenant_id=tenant_id, vehicle_id=vehicle_id, pickup=pickup, ret=ret, plate=plate)


async def _assert_driver_free(
    db: AsyncSession, *, tenant_id: int, driver: Optional[Driver],
    pickup: datetime, ret: datetime,
    exclude_booking_id: Optional[int] = None,
    include_completed: bool = False,
) -> None:
    """A driver drives one car at a time (2027-01-01). Same rule as the car: confirmed
    and running trips hold the driver, an unconfirmed one only until its pickup, and a
    late trip keeps the driver busy until the car is back."""
    if driver is None:
        return
    await hold(db, f"driver:{driver.id}")
    now = timeutils.now_utc()
    holding = holds_car(now)
    if include_completed:
        holding = or_(holding, Booking.status == BookingStatus.completed)
    starts = func.coalesce(Booking.pickup_at, Booking.start_date)
    ends = func.coalesce(Booking.scheduled_return_at, Booking.end_date)
    overlap = and_(starts < ret, ends > pickup)
    if pickup < now + timeutils.LATE_CAR_HOLD:
        # Still out on a late trip: busy whatever the agreed return said.
        overlap = or_(overlap, and_(Booking.status == BookingStatus.active, ends <= now, starts < ret))
    stmt = select(Booking.booking_number, Vehicle.plate_number).join(
        Vehicle, Vehicle.id == Booking.vehicle_id, isouter=True,
    ).where(
        Booking.driver_id == driver.id, Booking.tenant_id == tenant_id, holding, overlap,
    )
    if not include_completed:
        stmt = stmt.where(Booking.is_archived == False)  # noqa: E712
    if exclude_booking_id is not None:
        stmt = stmt.where(Booking.id != exclude_booking_id)
    clash = (await db.execute(stmt.limit(1))).first()
    if clash:
        number, plate = clash
        where = " ".join(x for x in (plate, f"({number})" if number else None) if x) or "another car"
        raise ConflictError(
            title="Driver Already Booked",
            message=f"{driver.full_name} is already driving {where} at that time. "
                    "Choose another driver or change the times.",
        )


def _price(
    *, service_type: str, vehicle: Vehicle, driver: Optional[Driver],
    pickup: datetime, ret: datetime,
    service_details: Optional[Dict[str, Any]], 
    toll_fees: Decimal, parking_fees: Decimal, delivery_fee: Decimal = Decimal("0"),
) -> Dict[str, Any]:
    """
    Dispatch to the pure engines + append flat fees (toll/parking/delivery).
    ✅ Rates come ONLY from vehicle/driver config — never from client input.
    ✅ Delivery fee is added post-engine as it's a phone-agreed surcharge.
    ✅ UNIFIED MODEL: Client drivers generate zero driver-payout logic.
    """
    
    # ✅ UNIFIED MODEL: If it's a client driver, the agency pays them 0.
    is_client_driver = driver and driver.employment_type == DriverEmploymentType.client
    effective_daily_fee = None if is_client_driver else (driver.daily_fee if driver else None)
    effective_ot_fee = None if is_client_driver else (driver.overtime_hourly_fee if driver else None)

    # Helper to append delivery fee line if present
    def _append_delivery(lines, total):
        if delivery_fee > 0:
            lines.append({"description": "Delivery Fee", "quantity": "1", "amount": delivery_fee})
            total += delivery_fee
        return lines, total

    if service_type == AIRPORT_TRANSFER:
        if not vehicle.supports_airport_transfer or not vehicle.airport_transfer_base_rate:
            raise BadRequestError(
                title="Airport Transfer Not Enabled",
                message="This vehicle isn't set up for airport transfers. Choose another vehicle or ask an administrator to add an airport transfer rate.",
            )
        try:
            quote = quote_airport_transfer(
                base_rate=Decimal(vehicle.airport_transfer_base_rate),
                toll_fees=Decimal(toll_fees), parking_fees=Decimal(parking_fees),
            )
        except ValueError as e:
            raise ValidationFailedError(title="Pricing Failed", message=str(e))
        
        lines = _lines_payload(quote)
        computed_total = quote.total
        lines, computed_total = _append_delivery(lines, computed_total)
        
        return {"daily_rate": vehicle.airport_transfer_base_rate, "billable_days": 1,
                "computed_total": computed_total, "lines": lines}

    if service_type == WEDDING:
        if not vehicle.supports_wedding_service or not vehicle.wedding_base_rate:
            raise BadRequestError(
                title="Wedding Service Not Enabled",
                message="This vehicle isn't set up for wedding bookings. Choose another vehicle or ask an administrator to add a wedding rate.",
            )
        details = service_details or {}
        try:
            quote = quote_wedding(
                base_rate=Decimal(vehicle.wedding_base_rate),
                overtime_hourly_rate=Decimal(effective_ot_fee) if effective_ot_fee else Decimal("0"),
                extra_hours=int(details.get("extra_hours", 0)),
                toll_fees=Decimal(details.get("toll_fees", 0)),
                decoration_fee=Decimal(details.get("decoration_fee", 0)),
                priority_booking_fee=Decimal(details.get("priority_booking_fee", 0)),
                fuel_fee=Decimal(details.get("fuel_fee", 0)),
            )
        except ValueError as e:
            raise ValidationFailedError(title="Pricing Failed", message=str(e))
            
        lines = _lines_payload(quote)
        computed_total = quote.total
        lines, computed_total = _append_delivery(lines, computed_total)
        
        return {"daily_rate": vehicle.wedding_base_rate, "billable_days": 1,
                "computed_total": computed_total, "lines": lines}

    if service_type == PRO_DRIVER:
        if not driver:
            raise BadRequestError(
                title="Driver Required",
                message="Choose a staff driver for this chauffeur booking before continuing.",
            )
        # Car + driver, each per day, at the rates agreed for this booking
        # (services/chauffeur.py). A client's own driver costs the agency nothing.
        try:
            sent = dict(service_details or {})
            if is_client_driver:
                sent.update(driver_rate=0, overtime_rate=0, night_rate=0)
            details = chauffeur.agree(
                sent, car_file=Decimal(vehicle.daily_rate or 0),
                driver_file=Decimal(effective_daily_fee or 0),
                overtime_file=Decimal(effective_ot_fee or 0),
                night_file=Decimal(0 if is_client_driver else (driver.night_accommodation_fee or 0)),
            )
            rates = chauffeur.rates(details)
            if rates.car_charged <= 0:
                raise BadRequestError(
                    title="Rate Not Configured",
                    message="This car has no daily rate. Type the car's rate per day for this booking, "
                            "or ask an administrator to add one.",
                )
            p = chauffeur.price(pickup, ret, rates, details,
                                overtime_rate=Decimal(effective_ot_fee) if effective_ot_fee else Decimal("0"))
        except ValueError as e:
            raise ValidationFailedError(title="Pricing Failed", message=str(e))
        lines, computed_total = _append_delivery(list(p.lines), p.gross)
        return {"daily_rate": rates.car_charged, "billable_days": p.days,
                "computed_total": computed_total, "lines": lines,
                "service_details": details, "discount": p.discount,
                "discount_reason": chauffeur.discount_reason(rates) if p.discount > 0 else None}

    # ✅ SELF-DRIVE: vehicle rate × days (the business rule, untouched)
    if not vehicle.daily_rate or Decimal(vehicle.daily_rate) <= 0:
        raise BadRequestError(
            title="Daily Rate Not Configured",
            message="This vehicle has no daily rate. Ask an administrator to add one before creating the booking.",
        )
    try:
        quote = quote_selfdrive(
            pickup_at=pickup, return_at=ret,
            daily_rate=Decimal(vehicle.daily_rate),
            driver_daily_fee=Decimal(effective_daily_fee) if effective_daily_fee else None,
        )
    except ValueError as e:
        raise ValidationFailedError(title="Pricing Failed", message=str(e))
        
    lines = _lines_payload(quote)
    computed_total = quote.total
    # Tolls and parking paid on the way (the Nairobi Expressway, JKIA parking on a
    # delivery run) are the client's to pay (user decision 2027-01-01).
    for label, amount in (("Toll Fees", Decimal(toll_fees or 0)), ("Parking Fees", Decimal(parking_fees or 0))):
        if amount > 0:
            lines.append({"description": label, "quantity": "1", "amount": amount})
            computed_total += amount
    lines, computed_total = _append_delivery(lines, computed_total)
    
    return {"daily_rate": vehicle.daily_rate, "billable_days": quote.billable_days,
            "computed_total": computed_total, "lines": lines}


def _quote_payload(service_type, pickup, ret, price) -> Dict[str, Any]:
    lines, total = list(price["lines"]), price["computed_total"]
    discount = Decimal(price.get("discount") or 0)
    if discount > 0:
        # A chauffeur car rate agreed below the rate on file (services/chauffeur.py).
        lines.append({"description": "Discount", "quantity": price.get("discount_reason") or "", "amount": -discount})
        total = total - discount
    payload = {
        "service_type": service_type,
        "pickup_at": timeutils.to_platform_iso(pickup),
        "scheduled_return_at": timeutils.to_platform_iso(ret),
        "billable_days": price["billable_days"],
        "daily_rate": price["daily_rate"],
        "lines": lines,
        "total": total,
        "currency_code": "KES",
    }
    if price.get("service_details") is not None:
        rates = chauffeur.rates(price["service_details"])
        if rates:
            payload["rates"] = {"car_rate": rates.car, "car_rate_file": rates.car_file, "driver_rate": rates.driver,
                                "overtime_rate": rates.overtime, "night_rate": rates.night}
    return payload


# =============================================================================
# MODE 1: QUOTE (NEW)
# =============================================================================
async def quote_new(
    db: AsyncSession, *, tenant_id: int, vehicle_id: int,
    pickup_raw: Optional[Any], return_raw: Optional[Any],
    service_type: str = SELFDRIVE, driver_id: Optional[int] = None,
    client_id: Optional[int] = None,
    service_details: Optional[Dict[str, Any]] = None,
    toll_fees: Decimal = Decimal("0"), parking_fees: Decimal = Decimal("0"),
    delivery_fee: Decimal = Decimal("0"), is_historical: bool = False,
    actual_return_raw: Optional[Any] = None,
) -> Dict[str, Any]:
    """Dry-run pricing with defaults (pickup=now, return=+1d) and conflict check."""
    vehicle = await _load_vehicle(db, tenant_id, vehicle_id, allow_historical=is_historical)
    driver = await load_driver_assignment(db, tenant_id, driver_id, client_id=client_id)

    pickup, ret = timeutils.resolve_schedule(pickup_raw, return_raw)
    try:
        timeutils.validate_new_schedule(pickup, ret, allow_historical=is_historical)
    except ValueError as e:
        raise ValidationFailedError(title="Invalid Schedule", message=str(e))

    actual_return = timeutils.normalize(actual_return_raw) if actual_return_raw else None
    if actual_return is not None:
        if not is_historical:
            raise ValidationFailedError(
                title="Invalid Actual Return",
                message="An actual return time can only be supplied for a backfilled rental.",
            )
        if actual_return >= timeutils.now_utc() or actual_return <= pickup:
            raise ValidationFailedError(
                title="Invalid Actual Return",
                message="The actual return time must be in the past and after pickup.",
            )

    is_ongoing_backfill = is_historical and actual_return is None
    if is_ongoing_backfill and (
        vehicle.is_archived
        or vehicle.status not in (VehicleStatus.available, VehicleStatus.rented)
    ):
        raise ConflictError(
            title="Vehicle Unavailable",
            message="This vehicle is not available for an ongoing rental record. Check its current booking and fleet status.",
        )

    occupancy_end = actual_return or ret
    await _assert_vehicle_free(db, tenant_id=tenant_id, vehicle_id=vehicle_id,
                               pickup=pickup, ret=occupancy_end, plate=vehicle.plate_number,
                               include_completed=is_historical)
    await _assert_driver_free(db, tenant_id=tenant_id, driver=driver, pickup=pickup, ret=occupancy_end,
                              include_completed=is_historical)

    price = _price(service_type=service_type, vehicle=vehicle, driver=driver,
                   pickup=pickup, ret=occupancy_end, service_details=service_details,
                   toll_fees=toll_fees, parking_fees=parking_fees,
                   delivery_fee=delivery_fee)
    return _quote_payload(service_type, pickup, ret, price)


# =============================================================================
# MODE 2: CREATE (COMMIT)
# =============================================================================
async def create_booking(db: AsyncSession, intent: BookingCreate, user: User) -> Booking:
    """Create a booking and its initial invoice and contract atomically."""
    # 1. Client (lifted)
    client = (await db.execute(select(Client).where(
        Client.id == intent.client_id, Client.tenant_id == user.tenant_id,
    ))).scalars().first()
    if not client:
        raise NotFoundError(
            title="Client Not Found",
            message="We couldn't find this client. Refresh the list and try again.",
        )
    if client.status != ClientStatus.active or client.is_archived:
        raise BadRequestError(
            title="Client Cannot Book",
            message="This client is not active or is archived. Complete verification before creating a booking.",
        )

    # A company pays: approved, and this person drives for it (app/companies/booking.py).
    company = await company_trips.check_trip(db, user.tenant_id, intent.company_id, client.id) \
        if intent.company_id is not None else None

    # 2. Vehicle + driver
    vehicle = await _load_vehicle(
        db, user.tenant_id, intent.vehicle_id, allow_historical=intent.is_historical,
    )
    # ✅ UNIFIED MODEL: Pass client.id to enforce linkage
    driver = await load_driver_assignment(db, user.tenant_id, intent.driver_id, client_id=client.id)

    # 3. ✅ Schedule: exact > legacy > defaults; aware-only validation
    pickup, ret = timeutils.resolve_schedule(
        intent.pickup_at or intent.start_date,
        intent.scheduled_return_at or intent.end_date,
    )
    try:
        timeutils.validate_new_schedule(pickup, ret, allow_historical=intent.is_historical)
    except ValueError as e:
        raise ValidationFailedError(title="Invalid Schedule", message=str(e))

    actual_return = timeutils.normalize(intent.actual_return_at) if intent.actual_return_at else None
    if actual_return is not None:
        if not intent.is_historical:
            raise ValidationFailedError(
                title="Invalid Actual Return",
                message="An actual return time can only be supplied for a backfilled rental.",
            )
        if actual_return >= timeutils.now_utc() or actual_return <= pickup:
            raise ValidationFailedError(
                title="Invalid Actual Return",
                message="The actual return time must be in the past and after pickup.",
            )

    occupancy_end = actual_return or ret
    await _assert_vehicle_free(db, tenant_id=user.tenant_id, vehicle_id=vehicle.id,
                               pickup=pickup, ret=occupancy_end, plate=vehicle.plate_number,
                               include_completed=intent.is_historical)
    await _assert_driver_free(db, tenant_id=user.tenant_id, driver=driver, pickup=pickup, ret=occupancy_end,
                              include_completed=intent.is_historical)

    is_ongoing_backfill = intent.is_historical and actual_return is None
    if is_ongoing_backfill and (
        vehicle.is_archived
        or vehicle.status not in (VehicleStatus.available, VehicleStatus.rented)
    ):
        raise ConflictError(
            title="Vehicle Unavailable",
            message="This vehicle is not available for an ongoing rental record. Check its current booking and fleet status.",
        )

    # 4. ✅ Price (server is source of truth)
    price = _price(service_type=intent.service_type, vehicle=vehicle, driver=driver,
                   pickup=pickup, ret=occupancy_end, service_details=intent.service_details,
                   toll_fees=intent.toll_fees, parking_fees=intent.parking_fees,
                   delivery_fee=intent.delivery_fee)

    # 5. Booking number + persist (both datetime pairs mirrored)
    booking_number = await generate_booking_number(db, user.tenant_id)
    db_booking = Booking(
        client_id=client.id, vehicle_id=vehicle.id,
        **(company_trips.trip_fields(company, intent.company_order_number, intent.company_approved_by)
           if company else {}),
        destination=intent.destination,
        pickup_location=intent.pickup_location, return_location=intent.return_location,
        start_date=pickup, end_date=ret,
        pickup_at=pickup, scheduled_return_at=ret,
        actual_return_at=actual_return,
        service_type=intent.service_type, service_details=price.get("service_details", intent.service_details),
        driver_id=driver.id if driver else None,
        toll_fees=intent.toll_fees, parking_fees=intent.parking_fees,
        delivery_fee=intent.delivery_fee,  # ✅ NEW: Persist delivery fee
        daily_rate=price["daily_rate"], billable_days=price["billable_days"],
        computed_total=price["computed_total"], total_amount=price["computed_total"],
        manually_adjusted=False, price_note=None,
        currency_code=intent.currency_code or "KES",
        tenant_id=user.tenant_id,
        status=(
            BookingStatus.completed if intent.is_historical and not is_ongoing_backfill
            else BookingStatus.active if is_ongoing_backfill
            else BookingStatus.pending
        ),
        booking_number=booking_number,
        # The car's deposit (none for trips typed in after the fact).
        deposit_amount=(
            Decimal(0) if intent.is_historical or is_ongoing_backfill else Decimal(vehicle.deposit_amount or 0)
        ),
    )
    if intent.is_historical and not is_ongoing_backfill:
        # A past trip typed in later: nothing left to check in.
        db_booking.checked_in_at = actual_return or ret
    db.add(db_booking)
    await db.flush()

    await ensure_invoice_for_booking(db_booking, db)
    if price.get("discount"):
        await chauffeur.move_discount(db, db_booking, price["discount"], reason=price.get("discount_reason"))
        await db.flush()
    await ensure_contract_for_booking(db_booking, db)

    # Backfilled ongoing rentals become active and mark the vehicle rented;
    # returned records leave current fleet status intact and flag mileage.
    if intent.is_historical:
        if is_ongoing_backfill:
            vehicle.status = VehicleStatus.rented
        else:
            vehicle.mileage_due = True
        from app.services.booking_lifecycle import BookingLifecycleService
        await BookingLifecycleService._create_commission_event(
            db, db_booking, user.tenant_id, user.id,
        )
    await db.commit()
    await db.refresh(db_booking)

    # Record the fleet transition for an already-started rental backfilled today.
    if is_ongoing_backfill:
        try:
            await VehicleActivityLogger.on_rented(
                db=db, tenant_id=user.tenant_id, user_id=user.id, vehicle=vehicle,
                booking_number=db_booking.booking_number, client_name=client.full_name,
            )
        except Exception as e:
            print(f"⚠️ Warning: Failed to log backfilled vehicle rental: {e}")

    # 7. Tasks + activity logs (non-blocking; lifted)
    try:
        await BookingTaskService.on_booking_created(
            db, db_booking, client.full_name, vehicle.plate_number,
            historical=intent.is_historical,
            ongoing=is_ongoing_backfill,
        )
    except Exception as e:
        print(f"⚠️ Warning: Failed to create tasks for booking {db_booking.id}: {e}")
    try:
        await BookingActivityLogger.on_created(
            db=db, tenant_id=user.tenant_id, user_id=user.id, booking=db_booking,
            client_name=client.full_name, client=client, vehicle=vehicle,
        )
    except Exception as e:
        print(f"⚠️ Warning: Failed to log booking creation: {e}")
    await db.commit()

    await invalidate_booking_cache(user.tenant_id)
    await invalidate_invoice_cache(user.tenant_id)
    if intent.is_historical:
        await invalidate_vehicle_cache(user.tenant_id)

    from sqlalchemy.orm import selectinload
    result = await db.execute(
        select(Booking).options(
            selectinload(Booking.client), selectinload(Booking.vehicle), selectinload(Booking.driver),
            selectinload(Booking.contract),
        ).where(Booking.id == db_booking.id)
    )
    return result.scalars().first()


# =============================================================================
# MODE 3 & 4: CHANGE (QUOTE + APPLY)
# =============================================================================
def _classify(old_p, old_r, new_p, new_r) -> str:
    p_moved, r_moved = new_p != old_p, new_r != old_r
    if p_moved:
        return "reschedule"
    if r_moved:
        return "extend" if new_r > old_r else "reduce"
    return "noop"


def _same_platform_clock(a: datetime, b: datetime) -> bool:
    """
    ✅ DAY-ONLY RULE: for extend/reduce the return clock time (hour:minute in
    platform time) must stay the same — only the date moves.
    """
    a_local = a.astimezone(timeutils.PLATFORM_TZ)
    b_local = b.astimezone(timeutils.PLATFORM_TZ)
    return (a_local.hour, a_local.minute) == (b_local.hour, b_local.minute)


def _guard_change(booking: Booking, kind: str, old_p: datetime, new_p: datetime, new_r: datetime) -> None:
    now = timeutils.now_utc()
    if booking.status in IMMUTABLE_STATUSES:
        raise ValidationFailedError(
            title="Booking Locked",
            message=f"This booking is {booking.status.value} and can no longer be changed.",
        )
    if kind == "noop":
        raise ValidationFailedError(
            title="No Changes Detected",
            message="Make at least one change before saving.",
        )
    # ✅ Overdue-active guard: an active trip can't be changed to a past return
    if booking.status == BookingStatus.active and kind in ("extend", "reduce") and new_r < now:
        raise ValidationFailedError(
            title="Return Must Be in the Future",
            message="The trip has started, so the new return time must be in the future.",
        )
    if kind == "reschedule":
        if booking.status == BookingStatus.active:
            raise ValidationFailedError(
                title="Trip Already Started",
                message="The trip has started. You can only extend or shorten the booking.",
            )
        if old_p <= now:
            raise ValidationFailedError(
                title="Pickup Time Has Passed",
                message="The pickup time has passed, so this booking can no longer be rescheduled.",
            )
        if new_p < now - timeutils.PAST_GRACE:
            raise ValidationFailedError(
                title="Pickup Must Be in the Future",
                message="Choose a pickup time in the future.",
            )


async def _driver_fee_for(db: AsyncSession, booking: Booking) -> Optional[Decimal]:
    if not booking.driver_id:
        return None
    driver = (await db.execute(select(Driver).where(Driver.id == booking.driver_id))).scalars().first()
    if not driver:
        return None
        
    # ✅ UNIFIED MODEL: Client drivers generate zero driver-payout logic
    if driver.employment_type == DriverEmploymentType.client:
        return None
        
    return Decimal(driver.daily_fee) if driver.daily_fee else None


async def _reprice_change(db: AsyncSession, booking: Booking, new_p: datetime, new_r: datetime):
    """Recompute-diff on the rate locked at creation. Non-selfdrive → delta 0.

    Only the days change the price. Delivery and anything else already in it was
    charged once: it isn't charged again, and it stays in the total."""
    old_p = timeutils.normalize(booking.pickup_at or booking.start_date)
    old_r = timeutils.normalize(booking.scheduled_return_at or booking.end_date)

    rates = chauffeur.rates(booking.service_details) if booking.service_type == PRO_DRIVER else None
    if rates is not None:
        # Chauffeur per day: the booking's own agreed rates, extra days included
        # (user decision 2027-01-02). A lower car rate stays a discount on them.
        driver = (await db.execute(select(Driver).where(Driver.id == booking.driver_id))).scalars().first() \
            if booking.driver_id else None
        overtime = Decimal(driver.overtime_hourly_fee or 0) if driver and \
            driver.employment_type != DriverEmploymentType.client else Decimal("0")
        try:
            before = chauffeur.price(old_p, old_r, rates, booking.service_details, overtime_rate=overtime)
            after = chauffeur.price(new_p, new_r, rates, booking.service_details, overtime_rate=overtime)
        except ValueError as e:
            raise ValidationFailedError(title="Pricing Failed", message=str(e))
        baseline = Decimal(booking.computed_total) if booking.computed_total is not None else before.gross
        delta = after.gross - before.gross
        lines = list(after.lines)
        already = baseline + delta - after.gross
        if already:
            lines.append({"description": "Delivery and other amounts already in the price",
                          "quantity": "1", "amount": already})
        return {"new_days": after.days, "new_engine_total": baseline + delta, "delta": delta, "lines": lines,
                "discount_diff": after.discount - before.discount}

    if booking.service_type != SELFDRIVE:
        return {"new_days": booking.billable_days or 1,
                "new_engine_total": booking.computed_total or booking.total_amount,
                "delta": Decimal("0"), "lines": []}

    rate = Decimal(booking.daily_rate) if booking.daily_rate else None
    if not rate:
        raise BadRequestError(
            title="Rate Missing",
            message="This booking has no saved daily rate, so its price can't be updated. Contact support for help.",
        )
    fee = await _driver_fee_for(db, booking)

    try:
        old_quote = quote_selfdrive(pickup_at=old_p, return_at=old_r, daily_rate=rate, driver_daily_fee=fee)
        new_quote = quote_selfdrive(pickup_at=new_p, return_at=new_r, daily_rate=rate, driver_daily_fee=fee)
    except ValueError as e:
        raise ValidationFailedError(title="Pricing Failed", message=str(e))

    baseline = Decimal(booking.computed_total) if booking.computed_total is not None else old_quote.total
    delta = new_quote.total - old_quote.total
    new_total = baseline + delta
    lines = _lines_payload(new_quote)
    already_charged = new_total - new_quote.total
    if already_charged:
        lines.append({"description": "Delivery and other amounts already in the price",
                      "quantity": "1", "amount": already_charged})
    return {"new_days": new_quote.billable_days, "new_engine_total": new_total,
            "delta": delta, "lines": lines}


def _day(dt: datetime) -> str:
    local = dt.astimezone(timeutils.PLATFORM_TZ)
    return f"{local.day} {local:%b} {local:%H:%M}"


def change_words(old_p: datetime, old_r: datetime, new_p: datetime, new_r: datetime) -> str:
    """The change in plain words, e.g. "Return moved from 15 Jul 10:00 to 13 Jul 10:00"."""
    bits = []
    if new_p != old_p:
        bits.append(f"Pickup moved from {_day(old_p)} to {_day(new_p)}")
    if new_r != old_r:
        bits.append(f"{'return' if bits else 'Return'} moved from {_day(old_r)} to {_day(new_r)}")
    return ", ".join(bits) or "Dates unchanged"


async def quote_change(
    db: AsyncSession, booking: Booking, *,
    new_pickup_raw: Optional[Any] = None, new_return_raw: Optional[Any] = None,
) -> Dict[str, Any]:
    """Dry-run change: classify → guard → day-only check → conflict-check → recompute-diff."""
    old_p = timeutils.normalize(booking.pickup_at or booking.start_date)
    old_r = timeutils.normalize(booking.scheduled_return_at or booking.end_date)
    new_p = timeutils.parse_datetime(new_pickup_raw, field_name="new_pickup_at") if new_pickup_raw else old_p
    new_r = timeutils.parse_datetime(new_return_raw, field_name="new_return_at") if new_return_raw else old_r

    kind = _classify(old_p, old_r, new_p, new_r)

    # ✅ BUSINESS RULE: extend/reduce are by whole days ONLY.
    # The return date may move; the return clock time must stay the same.
    if kind in ("extend", "reduce") and not _same_platform_clock(old_r, new_r):
        raise ValidationFailedError(
            title="Whole Days Only",
            message="Extensions and reductions are by whole days only. Keep the return time the same and change only the return date.",
        )

    _guard_change(booking, kind, old_p, new_p, new_r)
    try:
        timeutils.validate_order(new_p, new_r)
    except ValueError as e:
        raise ValidationFailedError(title="Invalid Schedule", message=str(e))

    vehicle = (await db.execute(select(Vehicle).where(Vehicle.id == booking.vehicle_id))).scalars().first()
    await _assert_vehicle_free(db, tenant_id=booking.tenant_id, vehicle_id=booking.vehicle_id,
                               pickup=new_p, ret=new_r,
                               plate=vehicle.plate_number if vehicle else str(booking.vehicle_id),
                               exclude_booking_id=booking.id)
    if booking.driver_id:
        driver = (await db.execute(select(Driver).where(Driver.id == booking.driver_id))).scalars().first()
        await _assert_driver_free(db, tenant_id=booking.tenant_id, driver=driver, pickup=new_p, ret=new_r,
                                  exclude_booking_id=booking.id)

    re = await _reprice_change(db, booking, new_p, new_r)
    current_total = Decimal(booking.total_amount)
    # What the client is charged more or less: the booking's price change, less any
    # change in a chauffeur car discount (it moves with the days).
    gross_delta = re["delta"]
    discount_diff = Decimal(re.get("discount_diff") or 0)
    delta = gross_delta - discount_diff

    # What happens to the money and the contract (the window shows this before saving).
    money = await booking_money(db, booking)
    has_real_invoice = (
        await db.execute(
            select(func.count(Invoice.id)).where(
                Invoice.booking_id == booking.id,
                Invoice.tenant_id == booking.tenant_id,
                Invoice.doc_type == "invoice",
                Invoice.status != InvoiceStatus.void,
            )
        )
    ).scalar_one() > 0
    # The deposit is its own pot: a date change moves the booking's charge only.
    booking_after = (money.booking_charged + delta) if has_real_invoice else (current_total + delta)
    charged_after = booking_after + money.deposit_asked
    owed_back_after, owes_after = money.after(booking_charged=booking_after)
    contract = await contract_versions.booking_contract(db, booking)
    contract_effect = None
    if contract and contract.status != ContractStatus.void:
        contract_effect = "resign" if contract_versions.client_signed(contract) else "updates"
    return {
        "kind": kind,
        "current": {
            "pickup_at": timeutils.to_platform_iso(old_p),
            "scheduled_return_at": timeutils.to_platform_iso(old_r),
            "billable_days": booking.billable_days,
            "total": current_total,
        },
        "new": {
            "pickup_at": timeutils.to_platform_iso(new_p),
            "scheduled_return_at": timeutils.to_platform_iso(new_r),
            "billable_days": re["new_days"],
            "total": re["new_engine_total"],
            "lines": re["lines"],
        },
        "delta_days": (re["new_days"] or 0) - (booking.billable_days or 0),
        "delta_amount": delta,
        "gross_delta": gross_delta,
        "discount_diff": discount_diff,
        "direction": "charge" if delta > 0 else ("credit" if delta < 0 else "none"),
        # The booking's price (before any invoice discount).
        "new_total": current_total + gross_delta,
        "currency_code": booking.currency_code or "KES",
        "money": {
            "kept": money.kept,
            "charged_before": money.charged,
            "charged_after": charged_after,
            # What the client would have overpaid. Nothing is refunded unless the
            # agency chooses to (see refund_decisions): this is the most they can give back.
            "overpaid": owed_back_after,
            "refund_owed": owed_back_after,
            "client_owes": owes_after,
        },
        "contract": contract_effect,
    }


async def apply_change(
    db: AsyncSession, booking: Booking, *, user: User,
    new_pickup_raw: Optional[Any] = None, new_return_raw: Optional[Any] = None,
    note: Optional[str] = None,
    refund: Optional[Decimal] = None,
) -> Dict[str, Any]:
    """Commit a quoted change: mutate snapshot, sync invoice document, log, invalidate.

    If the change leaves the client overpaid, `refund` says how much of it goes
    back (0 = no refund). It must be given then: refunds are the agency's choice."""
    payload = await quote_change(db, booking, new_pickup_raw=new_pickup_raw, new_return_raw=new_return_raw)
    cur = booking.currency_code or "KES"
    keep_amount = check_choice(payload["money"]["overpaid"], refund, cur)

    old_p = timeutils.normalize(booking.pickup_at or booking.start_date)
    old_r = timeutils.normalize(booking.scheduled_return_at or booking.end_date)
    new_p = timeutils.parse_datetime(payload["new"]["pickup_at"])
    new_r = timeutils.parse_datetime(payload["new"]["scheduled_return_at"])
    words = change_words(old_p, old_r, new_p, new_r)

    # Money the client is owed back before the change (it pays for added days first).
    credit = (await booking_money(db, booking)).refund_owed
    # Keep what the client signed BEFORE the dates move (it records the old ones).
    kept_version = await contract_versions.retire_signed_version(
        db, booking, reason=words, user_id=user.id
    )

    # ✅ Audit trail: capture the original end on first modification only
    if booking.original_end_date is None and payload["kind"] in ("extend", "reduce"):
        booking.original_end_date = old_r

    booking.pickup_at = new_p
    booking.scheduled_return_at = new_r
    booking.start_date = new_p          # keep legacy mirror in sync (Gantt/availability)
    booking.end_date = new_r
    chauffeur_rates = booking.service_type == PRO_DRIVER and chauffeur.rates(booking.service_details)
    if booking.service_type == SELFDRIVE or chauffeur_rates:
        booking.billable_days = payload["new"]["billable_days"]
        booking.computed_total = payload["new"]["total"]
    booking.total_amount = payload["new_total"]

    delta = Decimal(payload["delta_amount"])
    await match_invoices_to_change(booking, db, Decimal(payload["gross_delta"]), credit=credit)
    if payload["discount_diff"]:
        await db.flush()
        await chauffeur.move_discount(db, booking, Decimal(payload["discount_diff"]),
                                      reason=chauffeur.discount_reason(chauffeur_rates))
    if delta == 0:
        # Same price: an unpaid invoice still follows the new return date.
        open_invoice = (
            await db.execute(
                select(Invoice).where(
                    Invoice.booking_id == booking.id,
                    Invoice.tenant_id == booking.tenant_id,
                    Invoice.doc_type == "invoice",
                    Invoice.invoice_kind.notin_(("deposit", "extras")),
                    Invoice.status.in_(OPEN_INVOICE_STATUSES),
                )
            )
        ).scalars().first()
        if open_invoice:
            open_invoice.due_date = new_r

    # The app's sessions don't flush by themselves: save the invoice changes
    # before reading the money back, or it would show the old figures.
    await db.flush()
    if keep_amount > 0:
        await keep_overpaid(
            db, booking, keep_amount,
            reason=note or ("No refund for the changed dates" if not refund else "Part refund for the changed dates"),
            user_id=user.id,
        )
    after = await booking_money(db, booking)
    def fmt(v: Decimal) -> str:
        return f"{cur} {v:,.2f}".replace(".00", "")

    parts = [f"{words}."]
    if delta > 0:
        parts.append(f"Price up {fmt(delta)} to {fmt(Decimal(payload['new_total']))}.")
    elif delta < 0:
        parts.append(f"Price down {fmt(-delta)} to {fmt(Decimal(payload['new_total']))}.")
    if keep_amount > 0:
        parts.append(f"{fmt(keep_amount)} kept, no refund.")
    if after.refund_owed > 0:
        parts.append(f"{fmt(after.refund_owed)} to pay back to the client.")
    elif after.client_owes > 0:
        parts.append(f"The client owes {fmt(after.client_owes)}.")
    if kept_version:
        parts.append(f"Signed contract kept as version {kept_version.version}; the client signs version {kept_version.version + 1}.")
    try:
        await ActivityLogService.log(
            db=db, tenant_id=booking.tenant_id, user_id=user.id,
            action=f"booking_{payload['kind']}", label="Dates Changed",
            target_type="booking", target_id=booking.id,
            summary={"headline": " ".join(parts), "note": note},
            details={"delta_amount": str(payload["delta_amount"]),
                     "new_total": str(payload["new_total"]), "note": note,
                     "contract_version_kept": kept_version.version if kept_version else None},
        )
    except Exception as e:
        print(f"⚠️ Warning: Failed to log booking change: {e}")

    # ✅ Partner car on a running trip: keep its expected return in step (display only)
    if booking.status == BookingStatus.active:
        await sync_trip(db, booking)

    await db.commit()
    await db.refresh(booking)
    await invalidate_booking_cache(booking.tenant_id)
    await invalidate_invoice_cache(booking.tenant_id)
    return payload
