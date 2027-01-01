# app/routers/financials.py
"""
Financial Overview Dashboard — aggregated revenue, invoice status, and contract health.

✅ ERROR SYSTEM: No explicit raises (pure read-only endpoint).
✅ AUDIT: Aggregate NULLs handled gracefully via `or 0` / `or Decimal("0.00")`.
"""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import List

from fastapi import APIRouter, Depends, Request
from sqlalchemy import func, extract, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.database import get_db  # ✅ Updated to async DB path
from app.core.limiter import limiter   # 🚨 Rate limiter
from app.dependencies.auth import get_current_user
from app.dependencies.subscription import require_active_subscription
from types import SimpleNamespace

from app.models.users import User
from app.models.invoices import Invoice, InvoiceStatus
from app.models.contracts import Contract, ContractStatus
from app.models.payments import Payment, PaymentStatus
from app.models.bookings import Booking
from app.models.refunds import Refund
from app.services.earnings import (
    DEPOSIT_USED,
    REFUND_EFFECT,
    dashboard_windows,
    deposit_used_filters,
    earned_between,
    not_deposit_payment,
    refund_effect_between,
    refund_filters,
    waiting_to_be_paid,
)
from app.schemas.financials import (
    DashboardEarningsOut,
    FinancialOverviewOut, 
    RevenueOverview, 
    InvoiceStatusSummary, 
    ContractHealth,
    MonthlyRevenueItem,
    ActivityItem
)

router = APIRouter(prefix="/financials", tags=["financials"])

@router.get("/overview", response_model=FinancialOverviewOut)
@limiter.limit("30/minute")  # 🚨 Protects dashboard from being hammered on every page load
async def get_financial_overview(
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_active_subscription),
):
    tenant_id = current_user.tenant_id
    now = datetime.now(timezone.utc)

    # =====================================================
    # 1. REVENUE OVERVIEW
    # =====================================================
    
    # Deposits are held for the client, not income: the shared rule in
    # app/services/earnings.py (the Dashboard uses it too, so both agree).
    not_deposit = not_deposit_payment(tenant_id)
    deposit_used = DEPOSIT_USED
    used_filters = deposit_used_filters(tenant_id)

    # Total Revenue (sum of completed payments)
    total_revenue_stmt = select(func.sum(Payment.amount)).where(
        Payment.tenant_id == tenant_id,
        Payment.status == PaymentStatus.completed,
        not_deposit,
    )
    total_revenue_result = (await db.execute(total_revenue_stmt)).scalar() or Decimal("0.00")
    total_revenue_result += (
        await db.execute(
            select(func.coalesce(func.sum(deposit_used), 0))
            .select_from(Invoice)
            .join(Booking, Booking.id == Invoice.booking_id)
            .where(*used_filters)
        )
    ).scalar() or Decimal("0.00")
    # Money paid back comes off (deposits going home never counted); deposit money kept counts.
    total_revenue_result += await refund_effect_between(db, tenant_id)

    # Total Pending (sum of unpaid amounts on sent/partially_paid invoices)
    # ✅ FIXED: Changed Payment.tenant_id to Invoice.tenant_id (was a bug in original code)
    total_pending_stmt = select(func.sum(Invoice.amount_due - Invoice.amount_paid)).where(
        Invoice.tenant_id == tenant_id,
        Invoice.status.in_([InvoiceStatus.sent, InvoiceStatus.partially_paid])
    )
    total_pending_result = (await db.execute(total_pending_stmt)).scalar() or Decimal("0.00")

    # Monthly Trend (last 6 months of revenue)
    six_months_ago = now - timedelta(days=180)
    
    monthly_revenue_stmt = select(
        extract('month', Payment.paid_at).label('month'),
        func.sum(Payment.amount).label('amount')
    ).where(
        Payment.tenant_id == tenant_id,
        Payment.status == PaymentStatus.completed,
        Payment.paid_at >= six_months_ago,
        not_deposit,
    ).group_by(
        extract('month', Payment.paid_at)
    ).order_by(
        extract('month', Payment.paid_at)
    )
    
    monthly_revenue_query = list((await db.execute(monthly_revenue_stmt)).all())
    # Deposits used for extra charges count in the month the car was checked in.
    used_by_month = (
        await db.execute(
            select(extract('month', Booking.checked_in_at).label('month'), func.sum(deposit_used).label('amount'))
            .select_from(Invoice)
            .join(Booking, Booking.id == Invoice.booking_id)
            .where(*used_filters, Booking.checked_in_at >= six_months_ago)
            .group_by(extract('month', Booking.checked_in_at))
        )
    ).all()
    # Refunds and keep decisions count in the month they were recorded.
    refunds_by_month = (
        await db.execute(
            select(extract('month', Refund.paid_at).label('month'), func.sum(REFUND_EFFECT).label('amount'))
            .where(*refund_filters(tenant_id), Refund.paid_at >= six_months_ago)
            .group_by(extract('month', Refund.paid_at))
        )
    ).all()
    if used_by_month or refunds_by_month:
        merged: dict = {}
        for row in [*monthly_revenue_query, *used_by_month, *refunds_by_month]:
            if row.month is not None and row.amount:
                merged[row.month] = merged.get(row.month, Decimal("0")) + Decimal(str(row.amount))
        monthly_revenue_query = [SimpleNamespace(month=m, amount=merged[m]) for m in sorted(merged)]

    month_names = {
        1: "Jan", 2: "Feb", 3: "Mar", 4: "Apr", 5: "May", 6: "Jun",
        7: "Jul", 8: "Aug", 9: "Sep", 10: "Oct", 11: "Nov", 12: "Dec"
    }

    monthly_trend = [
        MonthlyRevenueItem(
            month=month_names[int(row.month)],
            amount=Decimal(str(row.amount))
        )
        for row in monthly_revenue_query if row.month is not None
    ]

    # Whole shillings: no cents on screen.
    avg_monthly_revenue = (total_revenue_result / 6).quantize(Decimal("1")) if monthly_trend else Decimal("0")

    revenue_overview = RevenueOverview(
        avg_monthly_revenue=avg_monthly_revenue,
        total_revenue=total_revenue_result,
        total_pending=total_pending_result,
        monthly_trend=monthly_trend
    )

    # =====================================================
    # 2. INVOICE STATUS SUMMARY
    # =====================================================
    
    paid_count_stmt = select(func.count(Invoice.id)).where(
        Invoice.tenant_id == tenant_id,
        Invoice.status == InvoiceStatus.paid
    )
    paid_count = (await db.execute(paid_count_stmt)).scalar() or 0

    pending_count_stmt = select(func.count(Invoice.id)).where(
        Invoice.tenant_id == tenant_id,
        Invoice.status.in_([InvoiceStatus.sent, InvoiceStatus.partially_paid])
    )
    pending_count = (await db.execute(pending_count_stmt)).scalar() or 0

    overdue_count_stmt = select(func.count(Invoice.id)).where(
        Invoice.tenant_id == tenant_id,
        Invoice.status == InvoiceStatus.overdue
    )
    overdue_count = (await db.execute(overdue_count_stmt)).scalar() or 0

    total_invoices = paid_count + pending_count + overdue_count

    paid_percentage = (paid_count / total_invoices * 100) if total_invoices > 0 else 0.0
    pending_percentage = (pending_count / total_invoices * 100) if total_invoices > 0 else 0.0
    overdue_percentage = (overdue_count / total_invoices * 100) if total_invoices > 0 else 0.0
    collection_rate = (paid_count / total_invoices * 100) if total_invoices > 0 else 0.0

    invoice_status = InvoiceStatusSummary(
        paid_count=paid_count,
        pending_count=pending_count,
        overdue_count=overdue_count,
        paid_percentage=round(paid_percentage, 1),
        pending_percentage=round(pending_percentage, 1),
        overdue_percentage=round(overdue_percentage, 1),
        collection_rate=round(collection_rate, 1)
    )

    # =====================================================
    # 3. CONTRACT HEALTH
    # =====================================================
    
    signed_count_stmt = select(func.count(Contract.id)).where(
        Contract.tenant_id == tenant_id,
        Contract.status == ContractStatus.signed
    )
    signed_count = (await db.execute(signed_count_stmt)).scalar() or 0

    draft_count_stmt = select(func.count(Contract.id)).where(
        Contract.tenant_id == tenant_id,
        Contract.status == ContractStatus.draft
    )
    draft_count = (await db.execute(draft_count_stmt)).scalar() or 0

    sent_count_stmt = select(func.count(Contract.id)).where(
        Contract.tenant_id == tenant_id,
        Contract.status == ContractStatus.sent
    )
    sent_count = (await db.execute(sent_count_stmt)).scalar() or 0

    total_contracts = signed_count + draft_count + sent_count

    signed_percentage = (signed_count / total_contracts * 100) if total_contracts > 0 else 0.0
    draft_percentage = (draft_count / total_contracts * 100) if total_contracts > 0 else 0.0
    sent_percentage = (sent_count / total_contracts * 100) if total_contracts > 0 else 0.0

    contract_health = ContractHealth(
        signed_count=signed_count,
        draft_count=draft_count,
        sent_count=sent_count,
        signed_percentage=round(signed_percentage, 1),
        draft_percentage=round(draft_percentage, 1),
        sent_percentage=round(sent_percentage, 1),
        total_active=signed_count
    )

    # =====================================================
    # 4. RECENT ACTIVITY
    # =====================================================
    
    activities: List[ActivityItem] = []

    # Fetch recent payments (last 3) using async outer joins
    recent_payments_stmt = select(
        Payment, Invoice.invoice_number, Booking.id.label('booking_id')
    ).outerjoin(
        Invoice,
        (Payment.invoice_id == Invoice.id) & (Invoice.tenant_id == tenant_id)
    ).outerjoin(
        Booking,
        (Invoice.booking_id == Booking.id) & (Booking.tenant_id == tenant_id)
    ).where(
        Payment.tenant_id == tenant_id,
        Payment.status == PaymentStatus.completed
    ).order_by(Payment.paid_at.desc()).limit(3)
    
    recent_payments_result = (await db.execute(recent_payments_stmt)).all()

    for p, inv_num, booking_id in recent_payments_result:
        ref_text = f"({p.reference})" if p.reference else ""
        activities.append(ActivityItem(
            id=f"pay_{p.id}",
            type="payment_received",
            title="Payment Received",
            description=f"KES {p.amount:,.2f} {ref_text}",
            timestamp=p.paid_at or p.created_at,
            link=f"/dashboard/bookings/{booking_id}" if booking_id else "/dashboard/payments"
        ))

    # Fetch recent signed contracts (last 2)
    recent_contracts_stmt = select(
        Contract, Booking.id.label('booking_id')
    ).join(
        Booking, Contract.booking_id == Booking.id
    ).where(
        Contract.tenant_id == tenant_id,
        Booking.tenant_id == tenant_id,
        Contract.status == ContractStatus.signed
    ).order_by(Contract.client_signed_at.desc()).limit(2)
    
    recent_contracts_result = (await db.execute(recent_contracts_stmt)).all()

    for c, booking_id in recent_contracts_result:
        activities.append(ActivityItem(
            id=f"con_{c.id}",
            type="contract_signed",
            title="Contract Signed",
            description=f"Contract #{c.contract_number} signed",
            timestamp=c.client_signed_at or c.created_at,
            link=f"/dashboard/bookings/{booking_id}"
        ))

    # Fetch recent sent contracts (last 2)
    recent_sent_contracts_stmt = select(
        Contract, Booking.id.label('booking_id')
    ).join(
        Booking, Contract.booking_id == Booking.id
    ).where(
        Contract.tenant_id == tenant_id,
        Booking.tenant_id == tenant_id,
        Contract.status == ContractStatus.sent
    ).order_by(Contract.updated_at.desc()).limit(2)

    recent_sent_contracts_result = (await db.execute(recent_sent_contracts_stmt)).all()

    for c, booking_id in recent_sent_contracts_result:
        activities.append(ActivityItem(
            id=f"con_sent_{c.id}",
            type="contract_sent",
            title="Contract Sent",
            description=f"Contract #{c.contract_number} sent",
            timestamp=c.updated_at or c.created_at,
            link=f"/dashboard/bookings/{booking_id}"
        ))

    # Sort by timestamp and take top 5 (filter out any None timestamps just in case)
    valid_activities = [a for a in activities if a.timestamp is not None]
    valid_activities.sort(key=lambda x: x.timestamp, reverse=True)
    recent_activity = valid_activities[:5]

    # =====================================================
    # RETURN COMBINED RESPONSE
    # =====================================================
    
    return FinancialOverviewOut(
        revenue_overview=revenue_overview,
        invoice_status=invoice_status,
        contract_health=contract_health,
        recent_activity=recent_activity
    )


@router.get("/dashboard-earnings", response_model=DashboardEarningsOut)
@limiter.limit("30/minute")
async def get_dashboard_earnings(
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_active_subscription),
):
    """The Dashboard's money cards, counted on the server with the same rule as
    Financials (deposits held, not earned), over every payment, not one page of them."""
    tenant_id = current_user.tenant_id
    windows = dashboard_windows(datetime.now(timezone.utc))
    return DashboardEarningsOut(
        **{name: await earned_between(db, tenant_id, start, end) for name, (start, end) in windows.items()},
        waiting_to_be_paid=await waiting_to_be_paid(db, tenant_id),
    )
