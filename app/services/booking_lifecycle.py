"""
BookingLifecycleService — SINGLE SOURCE OF TRUTH for booking + vehicle transitions.

✅ DESIGN GUARANTEES:
  - Tenant-scoped: every load verifies booking/vehicle belong to current_user.tenant_id.
  - Row-locked: SELECT ... FOR UPDATE on booking + vehicle kills double-rent races.
  - Idempotent: re-calling a completed transition returns current state, never corrupts.
  - Status-respecting: each transition only fires from its allowed source states.
  - Vehicle sync owned HERE: `rented` is set only by booking transitions, atomically.
  - Commission owned HERE: trial-exempt, rate from PlatformSettings, fires once per trip.
  - ✅ Activity Logs owned HERE: logged BEFORE commit (atomic with the transition,
    relationships still loaded → rich summaries, rows actually persist).
  - ✅ TRIP-START GATE owned HERE: no handover without a signed contract, 
    signed handover (if required), AND at least a partial payment.

✅ ERROR SYSTEM: typed AppException subclasses (app.core.errors).
"""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Optional

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.companies import terms as company_terms
from app.core import timeutils
from app.core.errors import (
    BadRequestError,
    ValidationFailedError,
    ConflictError,
    NotFoundError,
)
from app.core.free_tenant import is_free_tenant
from app.models.bookings import Booking, BookingStatus, CancellationReason, EarlyEndReason
from app.models.clients import Client, ClientStatus
from app.models.commission import CommissionEvent, CommissionStatus
from app.models.contracts import Contract
from app.models.invoices import Invoice
from app.models.platform_settings import PlatformSettings
from app.models.tenants import Tenant
from app.models.users import User, UserRole
from app.models.vehicles import Vehicle, VehicleStatus
from app.services.cache import invalidate_booking_cache, invalidate_vehicle_cache
from app.partners.end_reasons import END_REASON_LABELS
from app.partners.trips import sync_trip, undo_trip

# ✅ NEW: Activity Loggers
from app.services.activity_logs.service import ActivityLogService
from app.services.activity_logs.booking import BookingActivityLogger
from app.services.activity_logs.vehicle import VehicleActivityLogger


async def waiting_payment_reports(db: AsyncSession, booking: Booking) -> list:
    """Payments the client reported on this booking that nobody has checked yet."""
    from app.models.payments import Payment, PaymentStatus

    return list((await db.execute(
        select(Payment).join(Invoice, Invoice.id == Payment.invoice_id).where(
            Invoice.booking_id == booking.id, Invoice.tenant_id == booking.tenant_id,
            Payment.status == PaymentStatus.pending,
        ).order_by(Payment.id)
    )).scalars().all())


async def _assert_no_waiting_reports(db: AsyncSession, booking: Booking, *, by_client: bool) -> None:
    """A cancel waits until the client's payment reports are checked (user decision 2027-01-01):
    confirmed money then goes into the refund decision; rejected money never counted."""
    from app.services.deposits import money_text

    reports = await waiting_payment_reports(db, booking)
    if not reports:
        return
    if by_client:
        raise BadRequestError(
            title="Payment Still Being Checked",
            message="The agency is still checking a payment you reported for this booking. "
                    "Contact them to cancel it.",
        )
    cur = booking.currency_code or "KES"
    what = ", ".join(money_text(cur, p.amount) + (f" ({p.reference})" if p.reference else "") for p in reports)
    one = len(reports) == 1
    words = ("a payment", "hasn't", "it") if one else ("payments", "haven't", "them")
    raise ConflictError(
        title="Check the Payment First",
        message=f"The client reported {words[0]} of {what} that {words[1]} been checked. "
                f"Confirm or reject {words[2]} on the Money card first, then cancel.",
    )


async def _assert_car_still_free(db: AsyncSession, booking: Booking) -> None:
    """Confirming holds the car again: after its pickup passed unconfirmed, someone may have
    booked the car for these dates (services/car_hold.py)."""
    from app.services.booking_factory import _assert_vehicle_free

    vehicle = await db.get(Vehicle, booking.vehicle_id)
    try:
        await _assert_vehicle_free(
            db, tenant_id=booking.tenant_id, vehicle_id=booking.vehicle_id,
            pickup=booking.pickup_at or booking.start_date, ret=booking.scheduled_return_at or booking.end_date,
            plate=vehicle.plate_number if vehicle else "The car", exclude_booking_id=booking.id,
        )
    except ConflictError:
        plate = vehicle.plate_number if vehicle else "The car"
        raise ConflictError(
            title="Car Taken Meanwhile",
            message=f"While this booking waited unconfirmed, {plate} was booked for these dates. "
                    "Edit the booking to choose another car or new dates, then confirm it.",
        )
    # Its driver too: an unconfirmed booking lets its driver go after pickup (2027-01-01).
    if booking.driver_id:
        from app.models.drivers import Driver
        from app.services.booking_factory import _assert_driver_free

        driver = await db.get(Driver, booking.driver_id)
        try:
            await _assert_driver_free(
                db, tenant_id=booking.tenant_id, driver=driver,
                pickup=booking.pickup_at or booking.start_date, ret=booking.scheduled_return_at or booking.end_date,
                exclude_booking_id=booking.id,
            )
        except ConflictError:
            name = driver.full_name if driver else "The driver"
            raise ConflictError(
                title="Driver Taken Meanwhile",
                message=f"While this booking waited unconfirmed, {name} was booked to drive at these times. "
                        "Edit the booking to choose another driver or new dates, then confirm it.",
            )

# Ending a trip more than this long before its expected return needs a reason
# (End Trip Early). Within it, Complete Trip works without one.
EARLY_END_REASON_WINDOW = timedelta(hours=4)


def _client_name(booking: Optional[Booking]) -> Optional[str]:
    """✅ SAFE client name read — never lazy-loads (MissingGreenlet-proof)."""
    client = booking.__dict__.get("client") if booking is not None else None
    return client.full_name if client else None


class BookingLifecycleService:
    """All booking + vehicle state transitions live here."""

    # ─── LOCKED LOADERS (tenant-scoped) ────────────────────────────────────
    @staticmethod
    async def _load_booking_locked(
        db: AsyncSession, booking_id: int, tenant_id: int,
    ) -> Booking:
        from sqlalchemy.orm import selectinload
        stmt = (
            select(Booking)
            .options(
                selectinload(Booking.client),
                selectinload(Booking.vehicle),
                selectinload(Booking.driver),   # ✅ FIXED: was missing → MissingGreenlet on serialize
            )
            .where(Booking.id == booking_id, Booking.tenant_id == tenant_id)
            .with_for_update()
        )
        booking = (await db.execute(stmt)).scalars().unique().first()
        if not booking:
            raise NotFoundError(
                title="Booking Not Found",
                message="We couldn't find this booking. Refresh the list and try again.",
            )
        return booking

    @staticmethod
    async def _load_vehicle_locked(
        db: AsyncSession, vehicle_id: int, tenant_id: int,
    ) -> Vehicle:
        # populate_existing: read the car again once we hold it, never the copy loaded before waiting.
        stmt = (
            select(Vehicle).where(Vehicle.id == vehicle_id)
            .with_for_update().execution_options(populate_existing=True)
        )
        vehicle = (await db.execute(stmt)).scalars().first()
        if not vehicle or vehicle.tenant_id != tenant_id:
            raise NotFoundError(
                title="Vehicle Not Found",
                message="We couldn't find this vehicle. Refresh the list and try again.",
            )
        return vehicle

    @staticmethod
    async def _reload(db: AsyncSession, booking_id: int) -> Booking:
        from sqlalchemy.orm import selectinload
        stmt = (
            select(Booking)
            .options(
                selectinload(Booking.client),
                selectinload(Booking.vehicle),
                selectinload(Booking.driver),
            )
            .where(Booking.id == booking_id)
        )
        return (await db.execute(stmt)).scalars().unique().first()

    @staticmethod
    async def _invalidate(db: AsyncSession, tenant_id: int) -> None:
        await invalidate_booking_cache(tenant_id)
        await invalidate_vehicle_cache(tenant_id)

    # ─── TRIP-START GATE (signed contract + signed handover + money in) ────
    @classmethod
    async def _start_preconditions(cls, db: AsyncSession, booking: Booking) -> list:
        """
        ✅ TRIP-START GATE: no vehicle handover without:
        1. A signed contract.
        2. A signed handover checklist (ONLY if the vehicle has features configured).
        3. At least a partial payment.
        4. Signed company terms, when a company pays (or an admin's exception for this trip).
        Returns unmet preconditions ([] = clear).
        Manual start surfaces these as friendly errors; auto-start skips silently.
        """
        issues = []

        # 1. Contract signed?
        contract = (await db.execute(
            select(Contract).where(Contract.booking_id == booking.id)
        )).scalars().first()
        signed = bool(contract) and (
            getattr(contract, "signed_by_client", False) or contract.status == "signed"
        )
        if not signed:
            issues.append("contract")

        # ✅ NEW: 2. Handover signed? (Only blocks if the vehicle actually has a checklist)
        if contract and contract.handover_items:
            if not contract.handover_signed_at:
                issues.append("handover")

        # 3. Payment recorded? (partial or full)
        # (the booking's price, not its deposit)
        paid = (await db.execute(
            select(func.coalesce(func.sum(Invoice.amount_paid), 0)).where(
                Invoice.booking_id == booking.id,
                Invoice.tenant_id == booking.tenant_id,
                Invoice.invoice_kind.notin_(("deposit", "extras")),
            )
        )).scalar_one()
        if float(paid or 0) <= 0:
            issues.append("payment")

        # 4. A company pays: has it signed the agency's company terms?
        if await company_terms.blocks_start(db, booking):
            issues.append("company_terms")

        return issues

    # ─── CONFIRM (client-driven via quotation accept; NOT a dashboard button) ──
    @classmethod
    async def confirm(cls, db: AsyncSession, booking_id: int, current_user: User) -> Booking:
        booking = await cls._load_booking_locked(db, booking_id, current_user.tenant_id)

        if booking.status == BookingStatus.confirmed:
            return await cls._reload(db, booking.id)          # idempotent
        if booking.status != BookingStatus.pending:
            raise BadRequestError(
                title="Confirmation Not Allowed",
                message="Only pending bookings can be confirmed. Check the booking status and try again.",
            )
        await _assert_car_still_free(db, booking)

        booking.status = BookingStatus.confirmed

        # ✅ Log BEFORE commit: atomic with transition, relationships still loaded
        try:
            await BookingActivityLogger.on_status_changed(
                db=db,
                tenant_id=current_user.tenant_id,
                user_id=current_user.id,
                booking=booking,
                old_status="pending",
                new_status="confirmed",
            )
        except Exception as e:
            print(f"️ Warning: Failed to log booking confirmation: {e}")

        await db.commit()
        await cls._invalidate(db, current_user.tenant_id)

        return await cls._reload(db, booking.id)

    # ─── START TRIP (activate) ─────────────────────────────────────────────
    @classmethod
    async def start_trip(
        cls,
        db: AsyncSession,
        booking_id: int,
        current_user: User,
        bypass_handover: bool = False,
        pickup_mileage: Optional[int] = None,
    ) -> Booking:
        booking = await cls._load_booking_locked(db, booking_id, current_user.tenant_id)

        if booking.status == BookingStatus.active:
            return await cls._reload(db, booking.id)          # idempotent
        if booking.status != BookingStatus.confirmed:
            raise BadRequestError(
                title="Trip Can't Start",
                message="Confirm this booking before starting the trip.",
            )

        # ✅ TRIP-START GATE: friendly, specific blockers
        issues = await cls._start_preconditions(db, booking)
        if "contract" in issues:
            raise ConflictError(
                title="Contract Not Signed",
                message="This trip can't start yet because the rental contract isn't signed. Send the contract to the client and wait for them to sign it.",
            )
        # ✅ UPDATED: Only block if handover is missing AND user didn't choose to bypass
        if "handover" in issues and not bypass_handover:
            raise ConflictError(
                title="Handover Checklist Not Signed",
                message="This trip can't start yet because the vehicle handover checklist hasn't been signed. Please complete the handover process at pickup.",
            )
        if "payment" in issues:
            raise ConflictError(
                title="No Payment Recorded",
                message="This trip can't start yet because no payment has been recorded. Record at least a partial payment before handing over the vehicle.",
            )

        if "company_terms" in issues:
            raise ConflictError(
                title="Company Terms Not Signed",
                message=f"{booking.company_name or 'The company'} hasn't signed your company terms yet. Send them from the company's page, or an agency admin can allow this one trip.",
            )

        # Client must be active
        client = (await db.execute(
            select(Client).where(Client.id == booking.client_id)
        )).scalars().first()
        if not client or client.status != ClientStatus.active:
            raise BadRequestError(
                title="Client Not Active",
                message="Activate the client before starting this trip.",
            )

        vehicle = await cls._load_vehicle_locked(db, booking.vehicle_id, current_user.tenant_id)
        if vehicle.status == VehicleStatus.rented:
            raise ConflictError(
                title="Car Not Back Yet",
                message="This car is still out on another trip. Return it first, or choose another car.",
            )
        if vehicle.status != VehicleStatus.available:
            raise ConflictError(
                title="Vehicle Unavailable",
                message="This vehicle is not available. Choose another vehicle or check its current booking.",
            )

        # Odometer at pickup: typed by staff, else the car's last reading.
        last = int(vehicle.current_mileage or 0)
        if pickup_mileage is not None and pickup_mileage < last:
            raise ValidationFailedError(
                title="Check the Mileage",
                message=f"This car's last reading is {last} km, so it can't go out with less.",
                field_errors={"pickup_mileage": f"At least {last} km"},
            )
        booking.pickup_mileage = pickup_mileage if pickup_mileage is not None else last
        vehicle.current_mileage = booking.pickup_mileage

        old_status = booking.status
        booking.status = BookingStatus.active
        vehicle.status = VehicleStatus.rented   # ✅ owned exclusively by this transition

        # ✅ Partner car: its trip starts now (same transaction)
        await sync_trip(db, booking, starting=True)

        # ✅ Commission (trial-exempt, operator-triggered)
        await cls._create_commission_event(db, booking, current_user.tenant_id, current_user.id)

        # ✅ Log BEFORE commit (atomic; rich snapshots)
        try:
            await VehicleActivityLogger.on_rented(
                db=db,
                tenant_id=current_user.tenant_id,
                user_id=current_user.id,
                vehicle=vehicle,
                booking_number=booking.booking_number,
                client_name=_client_name(booking),
            )
        except Exception as e:
            print(f"⚠️ Warning: Failed to log vehicle rented: {e}")

        try:
            await BookingActivityLogger.on_status_changed(
                db=db,
                tenant_id=current_user.tenant_id,
                user_id=current_user.id,
                booking=booking,
                old_status=old_status,
                new_status="active",
            )
        except Exception as e:
            print(f"⚠️ Warning: Failed to log booking start: {e}")

        await db.commit()
        await cls._invalidate(db, current_user.tenant_id)

        return await cls._reload(db, booking.id)

    # ─── UNDO START ────────────────────────────────────────────────────────
    @classmethod
    async def undo_start(cls, db: AsyncSession, booking_id: int, current_user: User) -> Booking:
        """The trip was started by mistake (the client never took the car): back to
        confirmed, so it can be started again, changed or cancelled."""
        booking = await cls._load_booking_locked(db, booking_id, current_user.tenant_id)
        if booking.status == BookingStatus.confirmed:
            return await cls._reload(db, booking.id)          # idempotent
        if booking.status != BookingStatus.active:
            raise BadRequestError(
                title="Trip Not Running",
                message="Only a trip that is running can have its start undone.",
            )
        vehicle = await cls._load_vehicle_locked(db, booking.vehicle_id, current_user.tenant_id)

        # Partner car: the trip never happened, so it earns nothing (refused once a day was paid).
        await undo_trip(db, booking)
        commission = (await db.execute(
            select(CommissionEvent).where(CommissionEvent.booking_id == booking.id)
        )).scalars().first()
        if commission and commission.status == CommissionStatus.unpaid:
            commission.status = CommissionStatus.waived

        booking.status = BookingStatus.confirmed
        booking.pickup_mileage = None
        if vehicle.status == VehicleStatus.rented:
            vehicle.status = VehicleStatus.available

        await ActivityLogService.log(
            db=db,
            tenant_id=current_user.tenant_id,
            user_id=current_user.id,
            action="trip_start_undone",
            label="Trip Start Undone",
            target_type="booking",
            target_id=booking.id,
            summary={
                "booking_number": booking.booking_number,
                "client_name": _client_name(booking),
                "plate_number": vehicle.plate_number,
            },
        )
        await db.commit()
        await cls._invalidate(db, current_user.tenant_id)
        return await cls._reload(db, booking.id)

    # ─── COMPLETE (return) ─────────────────────────────────────────────────
    @staticmethod
    def return_time(booking: Booking, returned_at: Optional[datetime]) -> datetime:
        """When the car came back: now, or for a late trip a time staff typed,
        from the agreed return until now."""
        now = datetime.now(timezone.utc)
        if returned_at is None:
            return now
        came_back = timeutils.normalize(returned_at)
        agreed = timeutils.normalize(booking.scheduled_return_at or booking.end_date)
        if came_back > now + timeutils.PAST_GRACE:
            problem = "That time hasn't come yet. Choose now or earlier."
        elif came_back.replace(second=0, microsecond=0) < agreed.replace(second=0, microsecond=0):
            problem = "For a late car, choose a time from the agreed return until now."
        else:
            return min(max(came_back, agreed), now)
        raise ValidationFailedError(
            title="Check the Return Time", message=problem, field_errors={"returned_at": problem},
        )

    @classmethod
    async def complete(
        cls,
        db: AsyncSession,
        booking_id: int,
        current_user: User,
        early_end_reason: Optional[EarlyEndReason] = None,
        note: Optional[str] = None,
        returned_at: Optional[datetime] = None,
    ) -> Booking:
        """Return the car. With ``early_end_reason`` the agency is ending the
        trip early (reason required by the End Trip Early action). ``returned_at``
        says when a late car really came back; left out, it came back now."""
        booking = await cls._load_booking_locked(db, booking_id, current_user.tenant_id)

        if booking.status == BookingStatus.completed:
            return await cls._reload(db, booking.id)          # idempotent
        if booking.status != BookingStatus.active:
            raise BadRequestError(
                title="Trip Not Started",
                message="Only active bookings can be completed. Start the trip before marking it complete.",
            )

        # Ending well before the expected return needs a reason: a car fault
        # changes what a partner's car earns, so it must never be skipped.
        expected_return = booking.scheduled_return_at or booking.end_date
        if (
            early_end_reason is None
            and expected_return is not None
            and datetime.now(timezone.utc) < expected_return - EARLY_END_REASON_WINDOW
        ):
            raise ConflictError(
                title="Reason Needed",
                message="This trip isn't due back for more than 4 hours. Use End early and choose why it's ending early.",
            )

        came_back = cls.return_time(booking, returned_at)
        vehicle = await cls._load_vehicle_locked(db, booking.vehicle_id, current_user.tenant_id)

        booking.status = BookingStatus.completed
        booking.actual_return_at = came_back
        if early_end_reason is not None:
            booking.early_end_reason = early_end_reason.value

        # ✅ Vehicle returns to the rentable pool immediately; mileage tracked as a flag.
        vehicle.status = VehicleStatus.available
        vehicle.mileage_due = True

        # ✅ Partner car: its trip ends now, with the early-end reason if any
        await sync_trip(db, booking)

        if early_end_reason is not None:
            await ActivityLogService.log(
                db=db,
                tenant_id=current_user.tenant_id,
                user_id=current_user.id,
                action="booking_ended_early",
                label="Trip Ended Early",
                target_type="booking",
                target_id=booking.id,
                summary={
                    "booking_number": booking.booking_number,
                    "reason": END_REASON_LABELS[early_end_reason.value],
                },
                details={"reason": early_end_reason.value, "note": note},
            )

        # ✅ Log BEFORE commit (atomic; rich snapshots)
        try:
            await VehicleActivityLogger.on_returned(
                db=db,
                tenant_id=current_user.tenant_id,
                user_id=current_user.id,
                vehicle=vehicle,
                booking_number=booking.booking_number,
                client_name=_client_name(booking),
            )
        except Exception as e:
            print(f"⚠️ Warning: Failed to log vehicle returned: {e}")

        try:
            await BookingActivityLogger.on_status_changed(
                db=db,
                tenant_id=current_user.tenant_id,
                user_id=current_user.id,
                booking=booking,
                old_status="active",
                new_status="completed",
            )
        except Exception as e:
            print(f"️ Warning: Failed to log booking completion: {e}")

        await db.commit()
        await cls._invalidate(db, current_user.tenant_id)

        return await cls._reload(db, booking.id)

    # ─── CANCELLATION MONEY (guided cancel) ───────────────────────────────
    @staticmethod
    async def _settle_cancellation(
        db: AsyncSession,
        booking: Booking,
        reason: CancellationReason,
        fee: Optional[Decimal],
        user_id: Optional[int],
        note: Optional[str],
        refund: Optional[Decimal] = None,
        decide_refund: bool = True,
        who: Optional[str] = None,
    ) -> None:
        """`refund`: how much of any overpayment goes back (0 = none). Staff must
        choose when the client overpaid. A client cancelling online can't decide
        for the agency (decide_refund=False): the overpayment then shows as owed
        back, and the agency can still keep some or all of it from the booking."""
        from app.services import cancellation
        from app.services.activity_log import ActivityLogService
        from app.services.booking_money import booking_money
        from app.services.refund_decisions import check_choice, keep_overpaid

        now = datetime.now(timezone.utc)
        before = await booking_money(db, booking)
        rules = await cancellation.rules_for(db, booking.tenant_id)
        suggested = cancellation.suggest_fee(booking, reason, rules, before.rent, now)
        if fee is None:
            fee = suggested.fee
        fee = Decimal(fee)
        if fee < 0 or fee > before.rent:
            raise BadRequestError(
                title="Fee Out of Range",
                message=(
                    f"The cancellation fee must be between 0 and the booking's price "
                    f"({before.currency} {before.rent:,.2f})."
                ),
            )
        # After settling, the booking costs exactly the fee. Worked out here, not
        # re-read: the booking isn't marked cancelled yet at this point.
        # The deposit is voided, so all of it that came in is owed back too.
        overpaid, owes_after = before.after(booking_charged=fee, deposit_due=Decimal(0))
        keep_amount = check_choice(overpaid, refund, before.currency) if decide_refund else Decimal(0)

        done = await cancellation.settle(db, booking, fee)
        if keep_amount > 0:
            await keep_overpaid(
                db, booking, keep_amount,
                reason=note or ("No refund on cancelling" if not refund else "Part refund on cancelling"),
                user_id=user_id,
            )
        refund_owed = overpaid - keep_amount
        client_owes = owes_after

        cur = before.currency
        def fmt(v: Decimal) -> str:
            return f"{cur} {v:,.2f}".replace(".00", "")

        who = who or {
            CancellationReason.client_cancelled: "Cancelled by the client",
            CancellationReason.agency_cancelled: "Cancelled by the agency",
            CancellationReason.no_show: "Client didn't show up",
            CancellationReason.expired_unpaid: "Cancelled for not paying in time",
        }[reason]
        parts = [f"{who}.", f"Cancellation fee {fmt(fee)}." if fee > 0 else "No cancellation fee."]
        if keep_amount > 0:
            parts.append(f"{fmt(keep_amount)} kept, no refund.")
        if refund_owed > 0:
            parts.append(f"{fmt(refund_owed)} to pay back to the client.")
        elif client_owes > 0:
            parts.append(f"The client still owes {fmt(client_owes)}.")
        if done.contract == "voided":
            parts.append("Unsigned contract voided.")
        changed = fee != suggested.fee
        if changed:
            parts.append(f"(The rule suggested {fmt(suggested.fee)}.)")
        await ActivityLogService.log(
            db=db,
            tenant_id=booking.tenant_id,
            user_id=user_id,
            action="booking_cancel_settled",
            label="Cancellation Settled",
            target_type="booking",
            target_id=booking.id,
            summary={
                "headline": " ".join(parts),
                "reason": reason.value,
                "fee": fmt(fee),
                "suggested_fee": fmt(suggested.fee),
                "rule": suggested.rule,
                "refund_owed": fmt(refund_owed),
                "kept_no_refund": fmt(keep_amount),
                "client_owes": fmt(client_owes),
                "note": note,
            },
            details={
                "fee": str(fee),
                "suggested_fee": str(suggested.fee),
                "voided_invoices": done.voided_invoices,
                "fee_invoice": done.fee_invoice,
                "contract": done.contract,
            },
            priority=3,
        )

    # ─── CANCEL (with reason) ──────────────────────────────────────────────
    @classmethod
    async def cancel(
        cls,
        db: AsyncSession,
        booking_id: int,
        current_user: User,
        reason: CancellationReason,
        cancelled_by: Optional[int] = None,
        fee: Optional[Decimal] = None,
        note: Optional[str] = None,
        refund: Optional[Decimal] = None,
    ) -> Booking:
        """Cancel and settle the money (app/services/cancellation.py). `fee` is
        what the client pays for cancelling; left out, the agency's rule decides.
        `refund`: how much of any overpayment goes back (required if overpaid)."""
        booking = await cls._load_booking_locked(db, booking_id, current_user.tenant_id)

        if booking.status == BookingStatus.cancelled:
            return await cls._reload(db, booking.id)          # idempotent
        if booking.status == BookingStatus.completed:
            raise BadRequestError(
                title="Booking Already Complete",
                message="This booking is complete and can no longer be cancelled.",
            )
        # A running trip ends through Complete Trip or End Trip Early (with a
        # reason), never through cancel: the reason decides what a partner earns.
        if booking.status == BookingStatus.active:
            raise ConflictError(
                title="Trip Already Started",
                message="This trip has started, so it can't be cancelled. Use Complete trip, or End early and choose a reason.",
            )

        await _assert_no_waiting_reports(db, booking, by_client=False)
        await cls._settle_cancellation(db, booking, reason, fee, current_user.id, note, refund=refund)

        old_status = booking.status
        was_active = booking.status == BookingStatus.active

        booking.status = BookingStatus.cancelled
        booking.cancellation_reason = reason.value          # validated str-enum
        booking.cancelled_at = datetime.now(timezone.utc)
        booking.cancelled_by = cancelled_by or current_user.id

        if was_active:
            # Vehicle came back mid-trip → free it, flag mileage for logging.
            vehicle = await cls._load_vehicle_locked(db, booking.vehicle_id, current_user.tenant_id)
            vehicle.status = VehicleStatus.available
            vehicle.mileage_due = True

            # ✅ Log BEFORE commit
            try:
                await VehicleActivityLogger.on_returned(
                    db=db,
                    tenant_id=current_user.tenant_id,
                    user_id=current_user.id,
                    vehicle=vehicle,
                    booking_number=booking.booking_number,
                    client_name=_client_name(booking),
                )
            except Exception as e:
                print(f"⚠️ Warning: Failed to log vehicle return on cancel: {e}")

            # ✅ Partner car: a cancelled running trip ends now (started day counts)
            await sync_trip(db, booking)

        # ✅ Log BEFORE commit
        try:
            await BookingActivityLogger.on_status_changed(
                db=db,
                tenant_id=current_user.tenant_id,
                user_id=current_user.id,
                booking=booking,
                old_status=old_status,
                new_status="cancelled",
            )
        except Exception as e:
            print(f"⚠️ Warning: Failed to log booking cancel: {e}")

        await db.commit()
        await cls._invalidate(db, current_user.tenant_id)

        return await cls._reload(db, booking.id)

    # ─── COMMISSION (fires once per trip — SINGLE SOURCE OF TRUTH) ─────────
    @staticmethod
    async def _create_commission_event(
        db: AsyncSession,
        booking: Booking,
        tenant_id: int,
        created_by: Optional[int],
    ) -> None:
        """
        ✅ BILLING MODE GATE: commission accrues ONLY for PAYG tenants.
        - Subscription tenants (starter/pro/enterprise, monthly/annual) → NO commission
        - PAYG tenants (billing_cycle="pay_as_you_go") → commission per trip
        - Trial tenants (free_trial/starter_trial) → NO commission (legacy check)
        ✅ RATE: read from PlatformSettings (super-admin configurable).
        ✅ booking_id is unique → a trip can never be double-charged.
        """
        if is_free_tenant(tenant_id):
            return  # the free tenant never pays
        tenant = await db.get(Tenant, tenant_id)
        if not tenant:
            return  # No tenant → no commission

        # ✅ BILLING MODE CHECK: only PAYG tenants accrue commission
        is_payg = tenant.billing_cycle == "pay_as_you_go"
        if not is_payg:
            return  # subscription or trial mode → no commission

        # ✅ Legacy trial check (belt-and-suspenders)
        now = datetime.now(timezone.utc)
        in_trial = (
            tenant.trial_ends_at is not None
            and tenant.trial_ends_at > now
        )
        if in_trial:
            return  # trial trips are commission-free

        settings = (
            await db.execute(select(PlatformSettings).where(PlatformSettings.id == 1))
        ).scalars().first()
        amount = Decimal(settings.commission_amount) if settings else Decimal("150.00")

        # Started again after its start was undone: the same row counts again.
        again = (await db.execute(
            select(CommissionEvent).where(CommissionEvent.booking_id == booking.id)
        )).scalars().first()
        if again is not None:
            if again.status == CommissionStatus.waived:
                again.status, again.amount, again.trip_started_at = CommissionStatus.unpaid, amount, now
            return

        db.add(CommissionEvent(
            tenant_id=tenant_id,
            booking_id=booking.id,
            amount=amount,
            currency_code="KES",
            status=CommissionStatus.unpaid,
            created_by=created_by,
        ))

    # ─── CLIENT-DRIVEN (public, no authenticated user) — flush-only ───────
    @classmethod
    async def confirm_client(cls, db: AsyncSession, booking: Booking) -> Booking:
        """Quotation accept ⇒ confirmed. FLUSH only — caller commits atomically.
        Assumes booking already loaded (locked) by the caller."""
        if booking.status == BookingStatus.confirmed:
            return booking
        if booking.status != BookingStatus.pending:
            raise BadRequestError(
                title="Confirmation Unavailable",
                message="This booking can no longer be confirmed. Contact the agency for help.",
            )
        try:
            await _assert_car_still_free(db, booking)
        except ConflictError:
            raise BadRequestError(
                title="Contact the Agency",
                message="The car for this booking is no longer free for these dates. Contact the agency "
                        "to choose another car or new dates.",
            )
        booking.status = BookingStatus.confirmed

        # ✅ NEW: Log the booking confirmed (system/event driven)
        try:
            await BookingActivityLogger.on_status_changed(
                db=db,
                tenant_id=booking.tenant_id,
                user_id=None,
                booking=booking,
                old_status="pending",
                new_status="confirmed",
            )
        except Exception as e:
            print(f"⚠️ Warning: Failed to log client booking confirmation: {e}")

        await db.flush()
        return booking

    @classmethod
    async def cancel_client(
        cls, db: AsyncSession, booking: Booking, reason: CancellationReason,
    ) -> Booking:
        """Client cancel from the public portal. FLUSH only — caller commits."""
        if booking.status == BookingStatus.cancelled:
            return booking
        if booking.status == BookingStatus.completed:
            raise BadRequestError(
                title="Booking Already Complete",
                message="This booking is complete and can no longer be cancelled.",
            )
        # A running trip means the client has the car: only the agency can end it.
        if booking.status == BookingStatus.active:
            raise BadRequestError(
                title="Trip Already Started",
                message="Active trips can't be cancelled online. Contact the agency to end your trip.",
            )

        await _assert_no_waiting_reports(db, booking, by_client=True)
        # The agency's cancellation rule decides the fee (same as staff get suggested).
        await cls._settle_cancellation(db, booking, reason, None, None, None, decide_refund=False)

        old_status = booking.status
        was_active = booking.status == BookingStatus.active
        booking.status = BookingStatus.cancelled
        booking.cancellation_reason = reason.value
        booking.cancelled_at = datetime.now(timezone.utc)
        booking.cancelled_by = None

        if was_active:
            vehicle = await cls._load_vehicle_locked(db, booking.vehicle_id, booking.tenant_id)
            vehicle.status = VehicleStatus.available
            vehicle.mileage_due = True

            # ✅ Log vehicle return on client cancel (safe client read)
            try:
                await VehicleActivityLogger.on_returned(
                    db=db,
                    tenant_id=booking.tenant_id,
                    user_id=None,
                    vehicle=vehicle,
                    booking_number=booking.booking_number,
                    client_name=_client_name(booking),
                )
            except Exception as e:
                print(f"⚠️ Warning: Failed to log vehicle return on client cancel: {e}")

        # ✅ NEW: Log the booking status change
        try:
            await BookingActivityLogger.on_status_changed(
                db=db,
                tenant_id=booking.tenant_id,
                user_id=None,
                booking=booking,
                old_status=old_status,
                new_status="cancelled",
            )
        except Exception as e:
            print(f"️ Warning: Failed to log client booking cancel: {e}")

        await db.flush()
        return booking

    @classmethod
    async def expire_unconfirmed(cls, db: AsyncSession, booking: Booking) -> bool:
        """An unconfirmed booking whose original end date has passed cancels itself as
        expired (user decision 2027-01-01): no fee, anything paid shows as owed back and
        the agency decides. Left alone while a payment report waits. FLUSH only."""
        if booking.status != BookingStatus.pending or booking.is_archived:
            return False
        if await waiting_payment_reports(db, booking):
            return False
        await cls._settle_cancellation(
            db, booking, CancellationReason.expired_unpaid, Decimal(0), None, None, decide_refund=False,
            who="Cancelled by itself: never confirmed before its end date",
        )
        booking.status = BookingStatus.cancelled
        booking.cancellation_reason = CancellationReason.expired_unpaid.value
        booking.cancelled_at = datetime.now(timezone.utc)
        booking.cancelled_by = None
        await db.flush()
        return True
