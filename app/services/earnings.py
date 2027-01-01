# app/services/earnings.py
"""
Money an agency has earned: one rule for every screen that shows it.

Deposits are held for the client, not income (user decision 2026-12-23):
  - payments on deposit invoices never count;
  - the part of a deposit kept for extra charges at check-in does count, on the
    day the car was checked in (the deposit invoice then asks for just that).

Money paid back comes off on the day it went back (user decision 2027-01-01),
except deposit money going home, which never counted. Deposit money the agency
decides to keep instead of returning counts, on the day of that decision.
Keeping overpaid booking money changes nothing: it already counted when paid.
(refunds.deposit_part says which part of a row was deposit money.)

Financials and the Dashboard both use this, so they always agree.
"""
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Optional

from sqlalchemy import case, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.timeutils import PLATFORM_TZ
from app.models.bookings import Booking
from app.models.invoices import Invoice, InvoiceStatus
from app.models.payments import Payment, PaymentStatus
from app.models.refunds import Refund, RefundKind, RefundStatus


def not_deposit_payment(tenant_id: int):
    """Payments that aren't on one of the agency's deposit invoices."""
    deposit_invoice_ids = select(Invoice.id).where(Invoice.tenant_id == tenant_id, Invoice.invoice_kind == "deposit")
    return or_(Payment.invoice_id.is_(None), Payment.invoice_id.notin_(deposit_invoice_ids))


# The part of a deposit kept for charges: never more than was asked for, nor more than was paid.
DEPOSIT_USED = func.least(Invoice.amount_due, Invoice.amount_paid)


def deposit_used_filters(tenant_id: int):
    """Deposit invoices whose car has been checked in (only then is any of it kept)."""
    return (
        Invoice.tenant_id == tenant_id,
        Invoice.invoice_kind == "deposit",
        Invoice.status != InvoiceStatus.void,
        Booking.tenant_id == tenant_id,
        Booking.checked_in_at.is_not(None),
    )


# What one refund row does to earnings: booking money paid back comes off, deposit money kept counts.
REFUND_EFFECT = case(
    (Refund.kind == RefundKind.paid, -(Refund.amount - Refund.deposit_part)),
    else_=Refund.deposit_part,
)


def refund_filters(tenant_id: int):
    return (Refund.tenant_id == tenant_id, Refund.status == RefundStatus.completed)


async def refund_effect_between(
    db: AsyncSession, tenant_id: int, start: Optional[datetime] = None, end: Optional[datetime] = None
) -> Decimal:
    """What refunds and keep decisions from `start` to `end` add to earnings (below 0: take off)."""
    filters = list(refund_filters(tenant_id))
    if start is not None:
        filters.append(Refund.paid_at >= start)
    if end is not None:
        filters.append(Refund.paid_at < end)
    total = (await db.execute(select(func.coalesce(func.sum(REFUND_EFFECT), 0)).where(*filters))).scalar()
    return Decimal(str(total or 0))


async def earned_between(
    db: AsyncSession, tenant_id: int, start: Optional[datetime] = None, end: Optional[datetime] = None
) -> Decimal:
    """Money earned from `start` (included) to `end` (left out). None means no limit."""
    paid_on = func.coalesce(Payment.paid_at, Payment.created_at)
    pay_filters = [
        Payment.tenant_id == tenant_id,
        Payment.status == PaymentStatus.completed,
        not_deposit_payment(tenant_id),
    ]
    used_filters = list(deposit_used_filters(tenant_id))
    if start is not None:
        pay_filters.append(paid_on >= start)
        used_filters.append(Booking.checked_in_at >= start)
    if end is not None:
        pay_filters.append(paid_on < end)
        used_filters.append(Booking.checked_in_at < end)

    paid = (await db.execute(select(func.coalesce(func.sum(Payment.amount), 0)).where(*pay_filters))).scalar()
    used = (
        await db.execute(
            select(func.coalesce(func.sum(DEPOSIT_USED), 0))
            .select_from(Invoice)
            .join(Booking, Booking.id == Invoice.booking_id)
            .where(*used_filters)
        )
    ).scalar()
    refunds = await refund_effect_between(db, tenant_id, start, end)
    return Decimal(str(paid or 0)) + Decimal(str(used or 0)) + refunds


# Invoices still asking for money (the Dashboard's "Waiting to be paid").
OPEN_STATUSES = (InvoiceStatus.sent, InvoiceStatus.overdue, InvoiceStatus.partially_paid)


async def waiting_to_be_paid(db: AsyncSession, tenant_id: int) -> Decimal:
    """What clients still owe on open invoices, over all of them (never below zero per invoice).
    A quotation the client hasn't accepted isn't owed yet (user decision 2027-01-01)."""
    left = func.greatest(Invoice.amount_due - func.coalesce(Invoice.amount_paid, 0), 0)
    total = (
        await db.execute(
            select(func.coalesce(func.sum(left), 0)).where(
                Invoice.tenant_id == tenant_id, Invoice.status.in_(OPEN_STATUSES),
                Invoice.doc_type == "invoice",
            )
        )
    ).scalar()
    return Decimal(str(total or 0))


def dashboard_windows(now: datetime) -> dict[str, tuple[datetime, datetime]]:
    """The Dashboard's periods in Kenya time. Weeks start on Monday.

    Each "last ..." period only runs as far as the current one has, so a week
    or month that has just begun isn't compared with a whole one.
    """
    local = now.astimezone(PLATFORM_TZ)
    today = local.replace(hour=0, minute=0, second=0, microsecond=0)
    tomorrow = today + timedelta(days=1)

    week = today - timedelta(days=today.weekday())
    last_week = week - timedelta(days=7)

    month = today.replace(day=1)
    last_month = (month - timedelta(days=1)).replace(day=1)
    # Same day last month, or the whole of last month when it was shorter.
    try:
        last_month_end = last_month.replace(day=today.day) + timedelta(days=1)
    except ValueError:
        last_month_end = month
    last_month_end = min(last_month_end, month)

    year = today.replace(month=1, day=1)
    last_year = year.replace(year=year.year - 1)
    try:
        last_year_end = today.replace(year=today.year - 1) + timedelta(days=1)
    except ValueError:  # 29 February
        last_year_end = today.replace(year=today.year - 1, day=28) + timedelta(days=1)

    return {
        "this_week": (week, tomorrow),
        "last_week_so_far": (last_week, last_week + (tomorrow - week)),
        "this_month": (month, tomorrow),
        "last_month_so_far": (last_month, last_month_end),
        "this_year": (year, tomorrow),
        "last_year_so_far": (last_year, last_year_end),
    }
