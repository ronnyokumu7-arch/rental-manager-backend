"""Edit booking: change the car, client, driver, service, times or places, and
keep the money and the contract straight (user decision 2026-12-29).

Works like Change dates (booking_factory.quote_change / apply_change):
  - quote_edit() says what an edit would do; nothing is saved. apply_edit() does it.
  - Only what the edit really changes moves the price: the difference between the
    old and the new hire. Delivery, discounts, hand-set prices and anything else
    already in the price stay.
  - Another car or driver can have another rate. The agreed price is kept unless
    the agency picks the new rate (use_new_rate). A different service always
    takes its own price.
  - The invoices follow the price. If the client ends up overpaid, the agency
    says how much goes back (services/refund_decisions.py).
  - A contract the client signed is kept as signed and a new version goes out,
    unless only the places changed (staff can still make a new version).
  - The delivery fee (and, on self-drive and airport transfers, tolls and parking)
    can change: the price moves by the difference. Chauffeur and wedding keep
    theirs in service_details.
  - Notes and a mistyped mileage reading can be fixed any time; they never touch
    the price or the contract.
  - Once the trip is over only the places, notes and mileage can change: what the
    client pays then changes on the invoice (user decision 2027-01-01).
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any, Optional

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import timeutils
from app.core.errors import BadRequestError, ConflictError, NotFoundError, ValidationFailedError
from app.models.bookings import Booking, BookingStatus
from app.models.clients import Client
from app.models.contracts import ContractStatus
from app.models.drivers import Driver, DriverEmploymentType
from app.models.invoices import Invoice, InvoiceStatus
from app.models.users import User
from app.models.vehicles import Vehicle
from app.partners.trips import sync_trip
from app.services import chauffeur, contract_versions
from app.companies import booking as company_trips
from app.services.activity_log import ActivityLogService
from app.services.booking_factory import (
    AIRPORT_TRANSFER, LIVE_STATUSES, PRO_DRIVER, SELFDRIVE, WEDDING,
    _assert_driver_free, _assert_vehicle_free, change_words,
)
from app.services.booking_money import booking_money
from app.services.contracts import new_car_checklist
from app.services.deposits import money_text
from app.services.invoices import OPEN_INVOICE_STATUSES, match_invoices_to_change
from app.services.pricing_airport import quote_airport_transfer
from app.services.pricing_prodriver import quote_prodriver
from app.services.pricing_selfdrive import quote_selfdrive
from app.services.pricing_wedding import quote_wedding
from app.services.refund_decisions import check_choice, keep_overpaid

ZERO = Decimal(0)
# What the contract is about. Places alone don't send it back for signing.
SIGNED_FACTS = {"client_id", "vehicle_id", "driver_id", "service_type", "service_details", "dates"}
# What can still change once the trip is over: nothing the price or a partner's earnings hang on.
AFTER_TRIP = {"pickup_location", "return_location", "destination", "notes", "pickup_mileage", "return_mileage",
              "company_order_number", "company_approved_by"}
# Never about the price or the contract.
PAPERWORK = {"notes", "pickup_mileage", "return_mileage", "company_order_number", "company_approved_by"}
FEES = {"delivery_fee": "Delivery fee", "toll_fees": "Tolls", "parking_fees": "Parking"}
SERVICE_NAMES = {SELFDRIVE: "self-drive", PRO_DRIVER: "with a driver",
                 AIRPORT_TRANSFER: "airport transfer", WEDDING: "wedding service"}


@dataclass
class _Hire:
    """What the price depends on, before or after the edit."""
    service: str
    pickup: datetime
    ret: datetime
    base_rate: Decimal
    driver: Optional[Driver]
    details: dict
    booking: Booking
    tolls: Decimal = ZERO
    parking: Decimal = ZERO


def _staff_fee(driver: Optional[Driver], field: str) -> Decimal:
    """A client's own driver costs nothing."""
    if driver is None or driver.employment_type == DriverEmploymentType.client:
        return ZERO
    return Decimal(getattr(driver, field) or 0)


def _own_rate(service: str, vehicle: Vehicle, driver: Optional[Driver]) -> Decimal:
    """The rate this car (and driver) has for this service today."""
    if service == AIRPORT_TRANSFER:
        rate = vehicle.airport_transfer_base_rate if vehicle.supports_airport_transfer else None
        problem = ("Airport Transfer Not Enabled", "This vehicle isn't set up for airport transfers. Choose another "
                   "vehicle or ask an administrator to add an airport transfer rate.")
    elif service == WEDDING:
        rate = vehicle.wedding_base_rate if vehicle.supports_wedding_service else None
        problem = ("Wedding Service Not Enabled", "This vehicle isn't set up for wedding bookings. Choose another "
                   "vehicle or ask an administrator to add a wedding rate.")
    elif service == PRO_DRIVER:
        rate = Decimal(vehicle.daily_rate or 0) + _staff_fee(driver, "daily_fee")
        problem = ("Rate Not Configured", "The chauffeur booking has no rate. Ask an administrator to add a vehicle "
                   "rate and driver fee.")
    else:
        rate = vehicle.daily_rate
        problem = ("Daily Rate Not Configured", "This vehicle has no daily rate. Ask an administrator to add one "
                   "before updating the booking.")
    if not rate or Decimal(rate) <= 0:
        raise BadRequestError(title=problem[0], message=problem[1])
    return Decimal(rate)


def _hire_price(h: _Hire) -> tuple[Decimal, int]:
    """(price, days) of the hire itself, from the same engines as a new booking."""
    d, num = h.details, lambda key: Decimal(str(h.details.get(key) or 0))
    try:
        if h.service == AIRPORT_TRANSFER:
            q = quote_airport_transfer(base_rate=h.base_rate, toll_fees=h.tolls, parking_fees=h.parking)
        elif h.service == WEDDING:
            q = quote_wedding(base_rate=h.base_rate, overtime_hourly_rate=_staff_fee(h.driver, "overtime_hourly_fee"),
                              extra_hours=int(d.get("extra_hours") or 0), toll_fees=num("toll_fees"),
                              decoration_fee=num("decoration_fee"),
                              priority_booking_fee=num("priority_booking_fee"), fuel_fee=num("fuel_fee"))
        elif h.service == PRO_DRIVER and chauffeur.rates(d) is not None:
            p = chauffeur.price(h.pickup, h.ret, chauffeur.rates(d), d,
                                overtime_rate=_staff_fee(h.driver, "overtime_hourly_fee"))
            return p.gross, p.days
        elif h.service == PRO_DRIVER:
            q = quote_prodriver(base_rate=h.base_rate, overtime_hourly_rate=_staff_fee(h.driver, "overtime_hourly_fee"),
                                extra_hours=int(d.get("extra_hours") or 0),
                                accommodation_fee=num("accommodation_fee"), toll_fees=num("toll_fees"),
                                parking_fees=num("parking_fees"))
        else:
            q = quote_selfdrive(pickup_at=h.pickup, return_at=h.ret, daily_rate=h.base_rate,
                                driver_daily_fee=_staff_fee(h.driver, "daily_fee") or None)
            # Tolls and parking on the way are charged on self-drive too (user decision 2027-01-01).
            return q.total + h.tolls + h.parking, q.billable_days
    except ValueError as e:
        raise ValidationFailedError(title="Pricing Failed", message=str(e))
    return q.total, 1


async def _one(db: AsyncSession, model: Any, pk: Optional[int]) -> Any:
    if not pk:
        return None
    return (await db.execute(select(model).where(model.id == pk))).scalars().first()


def _check_mileage(booking: Booking, changed: dict) -> None:
    """A reading can be fixed only once it was typed, and the car can't come back with less."""
    if "pickup_mileage" in changed and booking.status not in (BookingStatus.active, BookingStatus.completed):
        raise BadRequestError(title="No Mileage Yet",
                              message="The trip hasn't started, so there's no mileage to fix yet.",
                              field_errors={"pickup_mileage": "Not started"})
    if "return_mileage" in changed and booking.return_mileage is None:
        raise BadRequestError(title="No Mileage Yet",
                              message="The car hasn't been checked in, so there's no return mileage to fix yet.",
                              field_errors={"return_mileage": "Not checked in"})
    out = changed.get("pickup_mileage", booking.pickup_mileage)
    back = changed.get("return_mileage", booking.return_mileage)
    if out is not None and back is not None and back < out:
        raise ValidationFailedError(
            title="Mileage Doesn't Add Up",
            message=f"The car went out at {out} km, so it can't come back with less.",
            field_errors={"return_mileage" if "return_mileage" in changed else "pickup_mileage":
                          f"At least {out} km" if "return_mileage" in changed else f"At most {back} km"},
        )


async def _plan(db: AsyncSession, booking: Booking, data: dict, use_new_rate: Optional[bool]) -> dict:
    """Checks the edit and works out what it changes. Changes nothing."""
    if booking.status == BookingStatus.cancelled:
        raise BadRequestError(title="Booking Cancelled", message="This booking was cancelled and can't be edited.")
    if booking.is_archived:
        raise BadRequestError(title="Booking Archived",
                              message="This booking is archived. Restore it first, then edit it.")
    data = dict(data)
    if "notes" in data:
        data["notes"] = (data["notes"] or "").strip() or None
    old_p = timeutils.normalize(booking.pickup_at or booking.start_date)
    old_r = timeutils.normalize(booking.scheduled_return_at or booking.end_date)
    new_p = timeutils.normalize(data.pop("pickup_at", None) or old_p)
    new_r = timeutils.normalize(data.pop("scheduled_return_at", None) or old_r)
    # The form's time boxes have no seconds: the same minute is the same time.
    minute = lambda t: t.replace(second=0, microsecond=0)
    new_p = old_p if minute(new_p) == minute(old_p) else new_p
    new_r = old_r if minute(new_r) == minute(old_r) else new_r

    # None means "not sent" for these: they can't be emptied.
    for required in ("client_id", "vehicle_id", "service_type", *FEES, "pickup_mileage", "return_mileage"):
        if data.get(required) is None:
            data.pop(required, None)
    if booking.company_id is None:
        data = {k: v for k, v in data.items() if k not in ("company_order_number", "company_approved_by")}
    changed = {k: v for k, v in data.items() if v != getattr(booking, k)}
    if new_p != old_p or new_r != old_r:
        changed["dates"] = (new_p, new_r)

    if booking.status == BookingStatus.completed and changed.keys() - AFTER_TRIP:
        raise ConflictError(
            title="Trip Finished",
            message="This trip is over, so only its places, notes and mileage can change. "
                    "To change what the client pays, change the invoice.",
        )
    _check_mileage(booking, changed)

    if booking.status == BookingStatus.active:
        # A running trip keeps its car: the client has it, and a partner's earnings are tied to it.
        if "vehicle_id" in changed:
            raise ConflictError(
                title="Trip Already Started",
                message="This trip has started, so its car can't be changed. End the trip early with a reason, "
                        "then start a new booking with the other car.",
            )
        if new_p != old_p:
            raise ConflictError(
                title="Trip Already Started",
                message="This trip has started, so its pickup time can't be changed.",
            )
        if new_r != old_r and new_r < timeutils.now_utc():
            raise ValidationFailedError(
                title="Return Must Be in the Future",
                message="The trip has started, so the new return time must be in the future.",
            )

    vehicle = await _one(db, Vehicle, changed.get("vehicle_id", booking.vehicle_id))
    if vehicle is None or vehicle.tenant_id != booking.tenant_id or ("vehicle_id" in changed and vehicle.is_archived):
        raise NotFoundError(title="Vehicle Not Available",
                            message="That vehicle is not available. Choose another vehicle and try again.")
    if "client_id" in changed:
        client = await _one(db, Client, changed["client_id"])
        if client is None or client.tenant_id != booking.tenant_id or client.is_archived:
            raise NotFoundError(title="Customer Not Available",
                                message="That customer is not available. Choose another customer and try again.")
        if booking.company_id is not None:      # the company's trip stays with the company's staff
            await company_trips.check_trip(db, booking.tenant_id, booking.company_id, client.id)
    if "dates" in changed or "vehicle_id" in changed:
        try:
            timeutils.validate_order(new_p, new_r)
        except ValueError as e:
            raise ValidationFailedError(title="Invalid Schedule", message=str(e))
        await _assert_vehicle_free(
            db, tenant_id=booking.tenant_id, vehicle_id=vehicle.id, pickup=new_p, ret=new_r,
            plate=vehicle.plate_number or "This vehicle", exclude_booking_id=booking.id,
        )

    old_driver = await _one(db, Driver, booking.driver_id)
    new_driver = await _one(db, Driver, changed["driver_id"]) if "driver_id" in changed else old_driver
    old_service = booking.service_type or SELFDRIVE
    service = changed.get("service_type", old_service)
    if {"toll_fees", "parking_fees"} & changed.keys() and service not in (SELFDRIVE, AIRPORT_TRANSFER):
        raise BadRequestError(title="Not for This Booking Type",
                              message="Tolls and parking can be changed here on self-drive and airport bookings only.")
    if service == PRO_DRIVER and new_driver is None and {"service_type", "driver_id"} & changed.keys():
        raise BadRequestError(title="Driver Required",
                              message="Choose a staff driver for this chauffeur booking before continuing.")
    if new_driver is not None and {"dates", "driver_id"} & changed.keys():
        await _assert_driver_free(db, tenant_id=booking.tenant_id, driver=new_driver, pickup=new_p, ret=new_r,
                                  exclude_booking_id=booking.id)

    # What the client is charged now: the invoices (after any discount), else the booking's price.
    money = await booking_money(db, booking)
    has_invoice = (await db.execute(
        select(func.count(Invoice.id)).where(
            Invoice.booking_id == booking.id, Invoice.tenant_id == booking.tenant_id,
            Invoice.doc_type == "invoice", Invoice.invoice_kind.notin_(("deposit", "extras")),
            Invoice.status != InvoiceStatus.void)
    )).scalar_one() > 0
    price_now = Decimal(money.booking_charged if has_invoice else booking.total_amount)

    # ---- the price: only the difference this edit makes
    delta, days, rate, choice = ZERO, booking.billable_days, booking.daily_rate, None
    gross_delta, discount_diff = ZERO, ZERO
    old_rates = chauffeur.rates(booking.service_details) if old_service == PRO_DRIVER else None
    sent = changed.get("service_details")
    typed = isinstance(sent, dict) and any(sent.get(k) not in (None, "") for k in
                                           ("car_rate", "driver_rate", "overtime_rate", "night_rate", "nights"))
    # A chauffeur booking priced per day (chauffeur.py): new ones, ones moved to chauffeur, and older
    # ones once staff type the rates. Older ones left alone keep their one-package price.
    per_day = service == PRO_DRIVER and (old_rates is not None or old_service != PRO_DRIVER or typed)
    if per_day:
        if new_driver is not None and new_driver.employment_type == DriverEmploymentType.client:
            sent = {**(sent if isinstance(sent, dict) else booking.service_details or {}),
                    "driver_rate": 0, "overtime_rate": 0, "night_rate": 0}
        # Rates count as typed only when this edit sends them; otherwise the booking's own are kept.
        base = sent if isinstance(sent, dict) else {k: v for k, v in (booking.service_details or {}).items()
                                                    if k not in chauffeur.RATE_KEYS}
        keep = old_rates
        if keep is not None and "driver_id" in changed:
            # Another driver: the new driver's own fees, except those typed in this edit.
            keep = chauffeur.Rates(car=keep.car, car_file=keep.car_file,
                                   driver=_staff_fee(new_driver, "daily_fee"),
                                   overtime=_staff_fee(new_driver, "overtime_hourly_fee"),
                                   night=_staff_fee(new_driver, "night_accommodation_fee"))
        try:
            agreed_details = chauffeur.agree(
                {k: v for k, v in base.items() if k != "car_rate_file"},
                car_file=Decimal(vehicle.daily_rate or 0), driver_file=_staff_fee(new_driver, "daily_fee"),
                overtime_file=_staff_fee(new_driver, "overtime_hourly_fee"),
                night_file=_staff_fee(new_driver, "night_accommodation_fee"),
                keep=keep, new_car="vehicle_id" in changed)
        except ValueError as e:
            raise ValidationFailedError(title="Invalid Rate", message=str(e))
        if agreed_details == (booking.service_details or {}):
            changed.pop("service_details", None)
        else:
            changed["service_details"] = agreed_details
    if {"dates", "vehicle_id", "driver_id", "service_type", "service_details", *FEES} & changed.keys() and per_day:
        fee = lambda key: Decimal(getattr(booking, key) or 0)
        new_fee = lambda key: Decimal(changed.get(key, getattr(booking, key)) or 0)
        if old_rates is not None:
            was = chauffeur.price(old_p, old_r, old_rates, booking.service_details,
                                  overtime_rate=_staff_fee(old_driver, "overtime_hourly_fee"))
            before, before_discount = was.gross, was.discount
        else:
            agreed = Decimal(booking.daily_rate) if booking.daily_rate else _own_rate(
                old_service, await _one(db, Vehicle, booking.vehicle_id) or vehicle, old_driver)
            before, _ = _hire_price(_Hire(old_service, old_p, old_r, agreed, old_driver,
                                          booking.service_details or {}, booking,
                                          fee("toll_fees"), fee("parking_fees")))
            before_discount = ZERO
        before += fee("delivery_fee")
        new_rates = chauffeur.rates(agreed_details)
        if new_rates.car_charged <= 0:
            raise BadRequestError(title="Rate Not Configured",
                                  message="This car has no daily rate. Type the car's rate per day, "
                                          "or ask an administrator to add one.")
        try:
            now = chauffeur.price(new_p, new_r, new_rates, agreed_details,
                                  overtime_rate=_staff_fee(new_driver, "overtime_hourly_fee"))
        except ValueError as e:
            raise ValidationFailedError(title="Pricing Failed", message=str(e))
        gross_delta = now.gross + new_fee("delivery_fee") - before
        discount_diff = now.discount - before_discount
        delta, days, rate = gross_delta - discount_diff, now.days, new_rates.car_charged
        if min(price_now, Decimal(booking.total_amount) - before_discount) + delta < 0:
            raise BadRequestError(title="Price Below Zero",
                                  message="This change would take the booking's price below zero. Change the invoice instead.")
        old_computed = Decimal(booking.computed_total) if booking.computed_total is not None else before
        computed = old_computed + gross_delta
    elif {"dates", "vehicle_id", "driver_id", "service_type", "service_details", *FEES} & changed.keys():
        if booking.daily_rate:
            agreed = Decimal(booking.daily_rate)
        else:
            old_vehicle = await _one(db, Vehicle, booking.vehicle_id) or vehicle
            agreed = _own_rate(old_service, old_vehicle, old_driver)
        fee = lambda key: Decimal(getattr(booking, key) or 0)
        new_fee = lambda key: Decimal(changed.get(key, getattr(booking, key)) or 0)
        old = _Hire(old_service, old_p, old_r, agreed, old_driver, booking.service_details or {}, booking,
                    fee("toll_fees"), fee("parking_fees"))
        before, _ = _hire_price(old)
        # The delivery fee sits outside the hire, in every service.
        before += fee("delivery_fee")
        details = changed.get("service_details", booking.service_details) or {}

        def after(base: Decimal) -> tuple[Decimal, int]:
            price, days = _hire_price(_Hire(service, new_p, new_r, base, new_driver, details, booking,
                                            new_fee("toll_fees"), new_fee("parking_fees")))
            return price + new_fee("delivery_fee"), days

        new_rate = agreed
        if service != old_service:
            new_rate = _own_rate(service, vehicle, new_driver)
        elif "vehicle_id" in changed or (service == PRO_DRIVER and "driver_id" in changed):
            own = _own_rate(service, vehicle, new_driver)
            if own != agreed:
                choice = {"agreed_rate": agreed, "new_rate": own,
                          "agreed_total": price_now + after(agreed)[0] - before,
                          "new_total": price_now + after(own)[0] - before}
                new_rate = own if use_new_rate else agreed
        price, days = after(new_rate)
        delta, rate = price - before, new_rate
        # Leaving a per-day chauffeur booking: its car discount goes with it.
        discount_diff = -chauffeur.discount_total(booking.service_details, booking.billable_days) \
            if old_rates is not None else ZERO
        gross_delta, delta = delta, delta - discount_diff
        if min(price_now, Decimal(booking.total_amount)) + delta < 0:
            raise BadRequestError(title="Price Below Zero",
                                  message="This change would take the booking's price below zero. Change the invoice instead.")
        old_computed = Decimal(booking.computed_total) if booking.computed_total is not None else before
        computed = old_computed + delta
    else:
        computed = booking.computed_total

    # ---- the money after it
    charged = price_now + delta
    back, owes = money.after(booking_charged=charged)

    contract = await contract_versions.booking_contract(db, booking)
    effect = None
    terms = changed.keys() - PAPERWORK
    if contract and contract.status != ContractStatus.void and terms:
        if not contract_versions.client_signed(contract):
            effect = "updates"
        # The driver of a company's trip signs without prices, so a new price alone is nothing to sign.
        elif booking.status in LIVE_STATUSES and (
            (delta != 0 and booking.company_id is None) or SIGNED_FACTS & terms
        ):
            effect = "resign"
        else:
            effect = "kept"
    return {
        "changed": changed, "old_dates": (old_p, old_r), "vehicle": vehicle, "driver": new_driver,
        "delta": delta, "gross_delta": gross_delta, "discount_diff": discount_diff, "days": days, "rate": rate, "computed": computed, "choice": choice, "credit": money.refund_owed,
        "quote": {
            "changed": sorted(changed),
            "price_before": price_now,
            "price_after": charged,
            "delta_amount": delta,
            "days_before": booking.billable_days,
            "days_after": days,
            "currency_code": booking.currency_code or "KES",
            "rate_choice": choice,
            "money": {
                "kept": money.kept, "charged_before": money.charged, "charged_after": charged + money.deposit_asked,
                # Only a lower price asks for a refund decision; anything owed before stays as it was.
                "overpaid": back if delta < 0 else ZERO, "refund_owed": back, "client_owes": owes,
            },
            "contract": effect,
        },
    }


async def quote_edit(db: AsyncSession, booking: Booking, data: dict, *, use_new_rate: Optional[bool] = None) -> dict:
    return (await _plan(db, booking, data, use_new_rate))["quote"]


async def apply_edit(
    db: AsyncSession, booking: Booking, data: dict, *, user: User,
    use_new_rate: Optional[bool] = None, refund: Optional[Decimal] = None,
) -> list[str]:
    """Make the edit in one save. Returns what changed (empty: nothing did)."""
    plan = await _plan(db, booking, data, use_new_rate)
    changed, quote, delta = plan["changed"], plan["quote"], plan["delta"]
    if not changed:
        return []
    cur = quote["currency_code"]
    keep = check_choice(quote["money"]["overpaid"], refund, cur)
    words = await _words(db, booking, plan)

    # Before anything moves: what the client signed is kept as they signed it.
    kept = None
    if quote["contract"] == "resign":
        kept = await contract_versions.retire_signed_version(db, booking, reason=words, user_id=user.id)

    readings = {f: getattr(booking, f) for f in ("pickup_mileage", "return_mileage")}
    for field, value in changed.items():
        if field != "dates":
            setattr(booking, field, value)
    if readings.keys() & changed.keys():
        await _fix_car_mileage(db, booking, plan["vehicle"], readings, changed)
    if "dates" in changed:
        new_p, new_r = changed["dates"]
        if booking.original_end_date is None and new_r != plan["old_dates"][1]:
            booking.original_end_date = plan["old_dates"][1]
        booking.pickup_at = booking.start_date = new_p
        booking.scheduled_return_at = booking.end_date = new_r
    booking.daily_rate, booking.billable_days = plan["rate"], plan["days"]
    booking.computed_total = plan["computed"]
    gross_delta, discount_diff = plan["gross_delta"], plan["discount_diff"]
    booking.total_amount = Decimal(booking.total_amount) + gross_delta   # before any invoice discount
    if "vehicle_id" in changed:
        await new_car_checklist(db, booking)

    if gross_delta != 0:
        await match_invoices_to_change(booking, db, gross_delta, credit=plan["credit"], note=f"{words}.")
    await db.flush()          # sessions here don't flush by themselves
    if discount_diff != 0:
        r = chauffeur.rates(booking.service_details)
        await chauffeur.move_discount(db, booking, discount_diff,
                                      reason=chauffeur.discount_reason(r, cur) if r else None)
        await db.flush()
    if "dates" in changed:
        await _move_due_date(db, booking)
    if keep > 0:
        await keep_overpaid(
            db, booking, keep, user_id=user.id,
            reason="No refund for the edited booking" if not refund else "Part refund for the edited booking",
        )
    if booking.status == BookingStatus.active:
        await sync_trip(db, booking)

    parts = [f"{words}."]
    if delta != 0:
        parts.append(f"Price {'up' if delta > 0 else 'down'} {money_text(cur, abs(delta))} to "
                     f"{money_text(cur, quote['price_after'])}.")
    if keep > 0:
        parts.append(f"{money_text(cur, keep)} kept, no refund.")
    if kept:
        parts.append(f"Signed contract kept as version {kept.version}; the client signs version {kept.version + 1}.")
    await ActivityLogService.log(
        db=db, tenant_id=booking.tenant_id, user_id=user.id, action="update_booking", label="Booking Updated",
        target_type="booking", target_id=booking.id,
        summary={"headline": " ".join(parts), "booking_number": booking.booking_number,
                 "changed_fields": quote["changed"]},
        details={"changed_fields": quote["changed"], "delta_amount": str(delta)},
        priority=2,
    )
    await db.commit()
    return quote["changed"]


async def _fix_car_mileage(db: AsyncSession, booking: Booking, vehicle: Vehicle, old: dict, changed: dict) -> None:
    """The car's own reading follows a fixed one, if it came from this trip and no later trip has
    gone out since (a later trip typed its own reading)."""
    later = (await db.execute(
        select(func.count(Booking.id)).where(
            Booking.tenant_id == booking.tenant_id, Booking.vehicle_id == vehicle.id, Booking.id != booking.id,
            Booking.status.in_((BookingStatus.active, BookingStatus.completed)),
            Booking.pickup_at > (booking.pickup_at or booking.start_date))
    )).scalar_one()
    if later:
        return
    for field in ("return_mileage", "pickup_mileage"):
        if field in changed and vehicle.current_mileage is not None and int(vehicle.current_mileage) == old[field]:
            vehicle.current_mileage = changed[field]
            return


async def _move_due_date(db: AsyncSession, booking: Booking) -> None:
    """An unpaid invoice is due when the car comes back."""
    invoice = (await db.execute(
        select(Invoice).where(
            Invoice.booking_id == booking.id, Invoice.tenant_id == booking.tenant_id,
            Invoice.doc_type == "invoice", Invoice.invoice_kind.notin_(("deposit", "extras")),
            Invoice.status.in_(OPEN_INVOICE_STATUSES))
    )).scalars().first()
    if invoice:
        invoice.due_date = booking.end_date


async def _words(db: AsyncSession, booking: Booking, plan: dict) -> str:
    """The edit in plain words, for the history and the kept contract version."""
    changed, bits = plan["changed"], []
    if "vehicle_id" in changed:
        old = await _one(db, Vehicle, booking.vehicle_id)
        bits.append(f"Car changed from {old.plate_number if old else 'none'} to {plan['vehicle'].plate_number}")
    if "client_id" in changed:
        client = await _one(db, Client, changed["client_id"])
        bits.append(f"Client changed to {client.full_name}")
    if "service_type" in changed:
        bits.append(f"Booking type changed to {SERVICE_NAMES.get(changed['service_type'], changed['service_type'])}")
    if "driver_id" in changed:
        bits.append(f"Driver changed to {plan['driver'].full_name}" if plan["driver"] else "Driver removed")
    if "service_details" in changed:
        bits.append("Service details changed")
    if "dates" in changed:
        bits.append(change_words(*plan["old_dates"], *changed["dates"]))
    if {"pickup_location", "return_location", "destination"} & changed.keys():
        bits.append("Places changed")
    cur = booking.currency_code or "KES"
    for key, name in FEES.items():
        if key in changed:
            was, now = Decimal(getattr(booking, key) or 0), Decimal(changed[key] or 0)
            bits.append(f"{name} added: {money_text(cur, now)}" if was == 0 else
                        f"{name} removed" if now == 0 else
                        f"{name} changed from {money_text(cur, was)} to {money_text(cur, now)}")
    if "notes" in changed:
        bits.append("Notes changed")
    for key, name in (("company_order_number", "LPO number"), ("company_approved_by", "Approved by")):
        if key in changed:
            bits.append(f"{name} set to {changed[key]}" if changed[key] else f"{name} removed")
    for key, name in (("pickup_mileage", "Mileage out"), ("return_mileage", "Mileage back")):
        if key in changed:
            bits.append(f"{name} fixed from {getattr(booking, key)} km to {changed[key]} km")
    return ". ".join(bits)
