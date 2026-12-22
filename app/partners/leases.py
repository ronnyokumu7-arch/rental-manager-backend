"""Lease periods (agreed with product, 2026-12-22).

* Every new contract has a lease of 1 to 12 months. It sets the last day of the
  partnership (``partner_agreements.lease_ends_on``). Cars added later by
  add-ons end with it.
* Both sides are reminded 30 and 7 days before the last day. To continue, the
  agency sends a renewal add-on with a new period (1 to 12 months).
* If nobody renews, the partnership ends after its last day: the cars go back
  to the agency's own fleet and stop earning. A car still out on a trip is never
  taken back mid-trip: the partnership ends once that trip is over.
* Partnerships that went live before leases existed stay open-ended until a
  contract or renewal sets a lease.
"""
from __future__ import annotations

import calendar
import logging
from datetime import date, datetime, timedelta
from typing import Optional

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import BadRequestError
from app.db.database import AsyncSessionLocal, set_system_rls_context
from app.models.notifications import NotificationPriority, NotificationType
from app.models.tenants import Tenant
from app.models.vehicles import Vehicle
from app.partners.earnings import PLATFORM_TZ
from app.partners.models import (
    Partner,
    PartnerAgreement,
    PartnerAgreementStatus,
    PartnerContract,
    PartnerNotification,
    PartnerTrip,
    PartnerTripStatus,
    PartnerVehicleAssignment,
)
from app.partners.security import utcnow
from app.services.activity_logs.service import ActivityLogService
from app.services.notification import NotificationService

logger = logging.getLogger(__name__)

MIN_MONTHS, MAX_MONTHS = 1, 12
REMINDERS = (30, 7)  # days before the last day
OPEN_STATUSES = ("sent", "changes_requested", "partner_signed")


def add_months(day: date, months: int) -> date:
    index = day.year * 12 + (day.month - 1) + months
    year, month = index // 12, index % 12 + 1
    return date(year, month, min(day.day, calendar.monthrange(year, month)[1]))


def lease_last_day(first_day: date, months: int) -> date:
    """The last day of a lease of ``months`` starting on ``first_day`` (3 months from 10 Jan: 9 Apr)."""
    check_months(months)
    return add_months(first_day, months) - timedelta(days=1)


def check_months(months: Optional[int]) -> int:
    if months is None or not MIN_MONTHS <= months <= MAX_MONTHS:
        raise BadRequestError(
            title="Choose a lease period",
            message="Choose a lease period from 1 to 12 months.",
            field_errors={"lease_months": "1 to 12 months"},
        )
    return months


def months_text(months: int) -> str:
    return "1 month" if months == 1 else f"{months} months"


def reminder_due(days_left: int, already: Optional[int]) -> Optional[int]:
    """Which reminder (30 or 7) to send now, if any. Pure."""
    if days_left < 0:
        return None
    for threshold in sorted(REMINDERS):  # 7 before 30: send only the most urgent one
        if days_left <= threshold and (already is None or already > threshold):
            return threshold
    return None


def renewal_first_day(agreement: PartnerAgreement, today: date) -> date:
    """A renewal follows on from the current lease, or starts today for an open-ended one."""
    if agreement.lease_ends_on is not None and agreement.lease_ends_on >= today:
        return agreement.lease_ends_on + timedelta(days=1)
    return today


def _local(moment: datetime) -> date:
    return moment.astimezone(PLATFORM_TZ).date()


async def _owner_id(db: AsyncSession, tenant_id: int) -> Optional[int]:
    return (await db.execute(select(Tenant.owner_id).where(Tenant.id == tenant_id))).scalar_one_or_none()


async def _tell_both(db: AsyncSession, agreement: PartnerAgreement, partner: Partner, *, partner_title: str,
                     partner_message: str, agency_title: str, agency_message: str) -> None:
    db.add(PartnerNotification(
        tenant_id=agreement.tenant_id, partner_id=partner.id, type="contract",
        title=partner_title, message=partner_message, action_url="/partner/contract",
    ))
    owner = await _owner_id(db, agreement.tenant_id)
    if owner is not None:
        await NotificationService.create(
            db=db, tenant_id=agreement.tenant_id, user_ids=owner, type=NotificationType.contract,
            priority=NotificationPriority.high, title=agency_title, message=agency_message,
            action_url=f"/dashboard/partners/{partner.id}", payload={"partner_id": partner.id},
        )


async def _remind(db: AsyncSession, agreement: PartnerAgreement, partner: Partner, days_left: int, which: int) -> None:
    when = f"{agreement.lease_ends_on:%d %b %Y}"
    left = "today" if days_left == 0 else ("tomorrow" if days_left == 1 else f"in {days_left} days")
    await _tell_both(
        db, agreement, partner,
        partner_title=f"Your lease ends {left}",
        partner_message=f"Your partnership lease ends on {when}. Talk to your agency if you'd like to renew it.",
        agency_title=f"{partner.full_name}'s lease ends {left}",
        agency_message=f"The lease ends on {when}. To continue, send a renewal add-on from {partner.full_name}'s page.",
    )
    agreement.lease_reminded = which


async def _end(db: AsyncSession, agreement: PartnerAgreement, partner: Partner, now: datetime) -> bool:
    """End a partnership whose lease is over. False while one of its cars is still on a trip."""
    assignments = (
        await db.execute(
            select(PartnerVehicleAssignment).where(
                PartnerVehicleAssignment.tenant_id == agreement.tenant_id,
                PartnerVehicleAssignment.partner_id == partner.id,
                PartnerVehicleAssignment.unassigned_at.is_(None),
            ).with_for_update()
        )
    ).scalars().all()
    car_ids = [a.vehicle_id for a in assignments]
    if car_ids:
        on_trip = (
            await db.execute(
                select(func.count()).select_from(PartnerTrip).where(
                    PartnerTrip.tenant_id == agreement.tenant_id,
                    PartnerTrip.vehicle_id.in_(car_ids),
                    PartnerTrip.status == PartnerTripStatus.active,
                )
            )
        ).scalar_one()
        if on_trip:
            return False

    # Trips that ran past the last day keep every day they earned.
    last_trip_end = (
        await db.execute(
            select(func.max(PartnerTrip.ended_at)).where(
                PartnerTrip.tenant_id == agreement.tenant_id, PartnerTrip.partner_id == partner.id
            )
        )
    ).scalar_one_or_none()
    ended_on = agreement.lease_ends_on
    if last_trip_end is not None:
        ended_on = max(ended_on, min(_local(last_trip_end), _local(now)))

    plates = []
    for a in assignments:
        a.unassigned_at = now
        vehicle = await db.get(Vehicle, a.vehicle_id)
        if vehicle is not None and vehicle.partner_id == partner.id:
            vehicle.partner_id = None
            plates.append(vehicle.plate_number)
    # Anything still waiting for signatures can no longer apply.
    for doc in (
        await db.execute(
            select(PartnerContract).where(
                PartnerContract.tenant_id == agreement.tenant_id,
                PartnerContract.partner_id == partner.id,
                PartnerContract.status.in_(OPEN_STATUSES),
            )
        )
    ).scalars().all():
        doc.status, doc.cancelled_at = "cancelled", now
        doc.cancel_reason = "The lease ended before this was signed."

    agreement.status = PartnerAgreementStatus.ended
    agreement.ended_on = ended_on
    agreement.ended_at = now
    agreement.end_reason = f"The lease ended on {agreement.lease_ends_on:%d %b %Y} and wasn't renewed."
    cars = ", ".join(plates)
    await _tell_both(
        db, agreement, partner,
        partner_title="Your lease has ended",
        partner_message=f"Your partnership lease ended on {agreement.lease_ends_on:%d %b %Y}."
        + (f" {cars} left the partnership." if plates else "")
        + " Money you earned stays on your statement until it's paid.",
        agency_title=f"{partner.full_name}'s lease has ended",
        agency_message=f"The lease ended on {agreement.lease_ends_on:%d %b %Y}."
        + (f" {cars} no longer earn for {partner.full_name} and are back in your fleet: "
           "archive them when the owner takes them home." if plates else "")
        + " Their balance stays on their statement until it's paid.",
    )
    await ActivityLogService.log(
        db=db, tenant_id=agreement.tenant_id, user_id=None, action="partner_lease_ended",
        label="Partner Lease Ended", target_type="partner", target_id=partner.id,
        details={"agreement_id": agreement.id, "lease_ends_on": str(agreement.lease_ends_on),
                 "ended_on": str(ended_on), "cars": plates},
    )
    return True


async def process_leases(db: AsyncSession, now: datetime) -> tuple[int, int]:
    """Send due reminders and end leases that are over. Returns (reminders, ended). Flushes, never commits."""
    today = _local(now)
    rows = (
        await db.execute(
            select(PartnerAgreement, Partner)
            .join(Partner, Partner.id == PartnerAgreement.partner_id)
            .where(
                PartnerAgreement.status == PartnerAgreementStatus.active,
                PartnerAgreement.lease_ends_on.is_not(None),
            )
            .with_for_update(of=PartnerAgreement)
        )
    ).all()
    reminders = ended = 0
    for agreement, partner in rows:
        days_left = (agreement.lease_ends_on - today).days
        if days_left < 0:
            if await _end(db, agreement, partner, now):
                ended += 1
            continue
        which = reminder_due(days_left, agreement.lease_reminded)
        if which is not None:
            await _remind(db, agreement, partner, days_left, which)
            reminders += 1
    await db.flush()
    return reminders, ended


async def run_partner_leases() -> None:
    """Scheduler entry point (hourly)."""
    async with AsyncSessionLocal() as db:
        try:
            await set_system_rls_context(db)
            reminders, ended = await process_leases(db, utcnow())
            await db.commit()
            if reminders or ended:
                logger.info(f"✅ Partner leases: {reminders} reminder(s), {ended} ended.")
        except Exception as e:
            await db.rollback()
            logger.error(f"❌ Partner lease job failed: {e}", exc_info=True)
