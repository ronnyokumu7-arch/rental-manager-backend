"""A trip a company pays for (corporate clients, step 2; user decisions 2027-01-02).

The booking keeps the person who travels (client_id) and also records the company that
pays (company_id). So:
  - invoices, receipts, money owed and refunds are the company's, never the driver's;
  - the driver sees the car, the dates and the contract, and no money;
  - a private trip has no company_id and never shows on the company's page.

Who pays is fixed when the booking is made: its invoices, receipts and contract follow it.
"""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
from typing import Optional

from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.companies import service
from app.companies.models import Company
from app.companies.schemas import CompanyAccountOut, CompanyOwingOut, CompanyTripOut
from app.core.errors import BadRequestError, ConflictError
from app.models.bookings import Booking, BookingStatus
from app.models.clients import Client
from app.models.invoices import Invoice, InvoiceStatus
from app.models.vehicles import Vehicle

OPEN = (InvoiceStatus.sent, InvoiceStatus.partially_paid, InvoiceStatus.overdue)
COUNTED = (*OPEN, InvoiceStatus.paid)


# ─── Booking a trip for a company ───────────────────────────────────────────

async def check_trip(db: AsyncSession, tenant_id: int, company_id: int, client_id: int) -> Company:
    """An approved company, and someone who drives for it today."""
    company = await service.load(db, tenant_id, company_id)
    if company.is_archived or company.status != "approved":
        state = "archived" if company.is_archived else {"pending": "not approved yet"}.get(company.status, company.status)
        raise BadRequestError(
            title="Company Can't Book",
            message=f"{company.name} is {state}. Only an approved company can pay for a trip.",
            field_errors={"company_id": "Not approved"},
        )
    found = await service.current_link(db, tenant_id, client_id)
    if not found or found[1].id != company.id:
        raise ConflictError(
            title="Not Their Staff",
            message=f"This person doesn't drive for {company.name}. Add them on the company's page first, "
                    "or choose someone who does.",
            field_errors={"client_id": "Not on this company's staff list"},
        )
    return company


def trip_fields(company: Company, order_number: Optional[str], approved_by: Optional[str]) -> dict:
    """What the booking keeps about the company. Without a name, its admin approved the trip."""
    admin = service.contact(company, "admin")
    return {
        "company_id": company.id,
        "company_order_number": order_number or None,
        "company_approved_by": approved_by or (admin.full_name if admin else None),
    }


async def assert_no_live_trips(db: AsyncSession, company: Company) -> None:
    live = (await db.execute(
        select(func.count(Booking.id)).where(
            Booking.company_id == company.id, Booking.tenant_id == company.tenant_id,
            Booking.status.in_((BookingStatus.pending, BookingStatus.confirmed, BookingStatus.active)))
    )).scalar_one()
    if live:
        raise BadRequestError(
            title="Company Has Trips",
            message=f"{company.name} has {live} {'trip' if live == 1 else 'trips'} booked or running. "
                    "Complete or cancel them before archiving this company.",
        )


# ─── The company's trips and money ──────────────────────────────────────────

def _left():
    return func.greatest(Invoice.amount_due - func.coalesce(Invoice.amount_paid, 0), 0)


async def owing(db: AsyncSession, tenant_id: int) -> list[CompanyOwingOut]:
    """Every company that still owes money. Same sum as /clients/money/owing."""
    left = _left()
    late = func.coalesce(Invoice.due_date < func.now(), False) | (Invoice.status == InvoiceStatus.overdue)
    rows = (await db.execute(
        select(Booking.company_id, Company.name, func.sum(left), func.sum(case((late, left), else_=0)))
        .select_from(Invoice)
        .join(Booking, Booking.id == Invoice.booking_id)
        .join(Company, Company.id == Booking.company_id)
        .where(Invoice.tenant_id == tenant_id, Booking.tenant_id == tenant_id, Invoice.doc_type == "invoice",
               Invoice.status.in_(OPEN), left > 0)
        .group_by(Booking.company_id, Company.name)
    )).all()
    return [CompanyOwingOut(company_id=c, company_name=n, owed=float(o or 0), overdue=float(d or 0))
            for c, n, o, d in rows]


async def account(db: AsyncSession, tenant_id: int, company_id: int) -> CompanyAccountOut:
    """The trips this company pays for, newest first, and what they add up to."""
    await service.load(db, tenant_id, company_id)
    rows = (await db.execute(
        select(Booking, Client.full_name, Vehicle)
        .join(Client, Client.id == Booking.client_id)
        .join(Vehicle, Vehicle.id == Booking.vehicle_id)
        .where(Booking.company_id == company_id, Booking.tenant_id == tenant_id)
        .order_by(func.coalesce(Booking.pickup_at, Booking.start_date).desc(), Booking.id.desc())
    )).all()
    invoices = (await db.execute(
        select(Invoice).join(Booking, Booking.id == Invoice.booking_id).where(
            Booking.company_id == company_id, Booking.tenant_id == tenant_id, Invoice.tenant_id == tenant_id,
            Invoice.doc_type == "invoice", Invoice.status.in_(COUNTED))
    )).scalars().all()

    now, zero = datetime.now(timezone.utc), Decimal(0)
    billed = paid = owed = overdue = deposits = zero
    per_trip: dict[int, list[Decimal]] = {}
    for inv in invoices:
        left = inv.remaining_balance if inv.status != InvoiceStatus.paid else zero
        billed += inv.amount_due or 0
        paid += inv.amount_paid or 0
        owed += left
        deposits += inv.amount_due or 0 if inv.invoice_kind == "deposit" else 0
        if inv.status == InvoiceStatus.overdue or (inv.due_date and inv.due_date < now):
            overdue += left
        sums = per_trip.setdefault(inv.booking_id, [zero, zero])
        sums[0] += inv.amount_due or 0
        sums[1] += left

    trips = [
        CompanyTripOut(
            booking_id=b.id, booking_number=b.booking_number, client_id=b.client_id, driver_name=name,
            vehicle_name=f"{car.make} {car.model}", vehicle_plate=car.plate_number,
            pickup_at=b.pickup_at or b.start_date, return_at=b.scheduled_return_at or b.end_date,
            status=getattr(b.status, "value", b.status), service_type=b.service_type,
            order_number=b.company_order_number, approved_by=b.company_approved_by,
            currency_code=b.currency_code or "KES",
            billed=float(per_trip.get(b.id, (zero, zero))[0]), owed=float(per_trip.get(b.id, (zero, zero))[1]),
        ) for b, name, car in rows
    ]
    held = [b for b, _, _ in rows if b.status != BookingStatus.cancelled]
    return CompanyAccountOut(
        billed=float(billed), deposits=float(deposits), paid=float(paid), owed=float(owed), overdue=float(overdue),
        trips_completed=sum(b.status == BookingStatus.completed for b in held),
        trips_active=sum(b.status == BookingStatus.active for b in held),
        trips_upcoming=sum(b.status in (BookingStatus.pending, BookingStatus.confirmed) for b in held),
        trips=trips,
    )
