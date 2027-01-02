"""A client at a glance, for the agency's client page: money and trips.

Money comes from the client's invoices (not quotations, drafts or void ones);
trips from their bookings. Same access as opening the client.
"""
from datetime import datetime, timezone
from decimal import Decimal

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel
from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.limiter import limiter
from app.db.database import get_db
from app.dependencies.subscription import require_active_subscription
from app.models.bookings import Booking, BookingStatus
from app.models.invoices import Invoice, InvoiceStatus
from app.models.users import User
from app.dependencies.tenant import TenantScope, get_tenant_scope
from ._helpers import get_authorized_client_async

router = APIRouter()

OPEN = {InvoiceStatus.sent, InvoiceStatus.partially_paid, InvoiceStatus.overdue}
COUNTED = OPEN | {InvoiceStatus.paid}


class ClientOwingOut(BaseModel):
    client_id: int
    owed: float
    overdue: float


@router.get("/money/owing", response_model=list[ClientOwingOut])
@limiter.limit("60/minute")
async def clients_owing(
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_active_subscription),
    scope: TenantScope = Depends(get_tenant_scope),
):
    """Every client who still owes money, and how much (the Clients page's Owes money
    filter). Same rule as the client summary: open invoices, less what came in."""
    left = func.greatest(Invoice.amount_due - func.coalesce(Invoice.amount_paid, 0), 0)
    late = func.coalesce(Invoice.due_date < func.now(), False) | (Invoice.status == InvoiceStatus.overdue)
    stmt = (
        select(Booking.client_id, func.sum(left), func.sum(case((late, left), else_=0)))
        .join(Booking, Booking.id == Invoice.booking_id)
        # A company's trips are the company's to pay (/companies/money/owing).
        .where(Invoice.doc_type == "invoice", Invoice.status.in_(OPEN), left > 0, Booking.company_id.is_(None))
        .group_by(Booking.client_id)
    )
    if scope.tenant_id is not None:
        stmt = stmt.where(Invoice.tenant_id == scope.tenant_id)
    rows = (await db.execute(stmt)).all()
    return [ClientOwingOut(client_id=c, owed=float(o or 0), overdue=float(d or 0)) for c, o, d in rows if c]


class ClientSummaryOut(BaseModel):
    billed: float
    paid: float
    owed: float
    overdue: float
    open_invoices: int
    trips_completed: int
    trips_upcoming: int
    trips_active: int
    first_trip_at: datetime | None
    last_trip_at: datetime | None


@router.get("/{client_id}/summary", response_model=ClientSummaryOut)
@limiter.limit("60/minute")
async def client_summary(
    request: Request,
    client_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_active_subscription),
):
    client = await get_authorized_client_async(client_id, current_user, db)
    now = datetime.now(timezone.utc)

    invoices = (
        await db.execute(
            select(Invoice)
            .join(Booking, Booking.id == Invoice.booking_id)
            .where(
                Booking.client_id == client.id,
                Booking.company_id.is_(None),  # the company pays for those
                Invoice.tenant_id == client.tenant_id,
                Invoice.doc_type == "invoice",
                Invoice.status.in_(COUNTED),
            )
        )
    ).scalars().all()
    billed = paid = owed = overdue = Decimal("0")
    open_count = 0
    for inv in invoices:
        billed += inv.amount_due or 0
        paid += inv.amount_paid or 0
        if inv.status in OPEN and inv.remaining_balance > 0:
            open_count += 1
            owed += inv.remaining_balance
            if inv.status == InvoiceStatus.overdue or (inv.due_date and inv.due_date < now):
                overdue += inv.remaining_balance

    bookings = (
        await db.execute(
            select(Booking.status, Booking.start_date).where(
                Booking.client_id == client.id, Booking.tenant_id == client.tenant_id, Booking.is_archived.is_(False)
            )
        )
    ).all()
    held = [b for b in bookings if b.status != BookingStatus.cancelled]
    starts = sorted(b.start_date for b in held)
    return ClientSummaryOut(
        billed=float(billed),
        paid=float(paid),
        owed=float(owed),
        overdue=float(overdue),
        open_invoices=open_count,
        trips_completed=sum(1 for b in held if b.status == BookingStatus.completed),
        trips_upcoming=sum(1 for b in held if b.status in (BookingStatus.pending, BookingStatus.confirmed)),
        trips_active=sum(1 for b in held if b.status == BookingStatus.active),
        first_trip_at=starts[0] if starts else None,
        last_trip_at=starts[-1] if starts else None,
    )
