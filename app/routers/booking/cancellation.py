"""Guided cancel preview: what cancelling this booking would cost for each reason.

Read-only. The numbers come from app/services/cancellation.py (the same code the
cancel itself uses), so the preview and the result always agree.
"""
from datetime import datetime
from typing import Optional

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel

from app.core.limiter import limiter
from app.db.database import get_db
from app.dependencies.auth import get_current_user
from app.models.users import User
from app.services import cancellation
from app.services.booking_lifecycle import waiting_payment_reports
from ._helpers import get_authorized_booking_async
from sqlalchemy.ext.asyncio import AsyncSession

router = APIRouter()


class CancelOption(BaseModel):
    reason: str
    fee: float
    rule: str


class CancelRulesOut(BaseModel):
    free_hours: int
    late_fee_days: float
    no_show_percent: int


class CancelPreviewOut(BaseModel):
    currency_code: str
    charged: float
    kept: float
    # Overpaid money the agency already decided to keep (no refund) earlier.
    kept_no_refund: float = 0
    pickup_at: datetime
    hours_before_pickup: float
    rules: CancelRulesOut
    options: list[CancelOption]
    has_contract: bool
    contract_signed: bool
    open_invoices: int
    # The pots, so the window works out both ways like the server does.
    booking_received: float = 0
    deposit_received: float = 0
    settled_back: float = 0
    # Payment reports nobody has checked: cancel waits until they're confirmed or rejected.
    waiting_reports: int = 0
    waiting_amount: float = 0


@router.get("/{booking_id}/cancel-preview", response_model=CancelPreviewOut)
@limiter.limit("60/minute")
async def cancel_preview(
    request: Request,
    booking_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    booking = await get_authorized_booking_async(booking_id, current_user, db)
    p = await cancellation.preview(db, booking)
    waiting = await waiting_payment_reports(db, booking)
    return CancelPreviewOut(
        currency_code=p.currency,
        charged=float(p.charged),
        kept=float(p.kept),
        kept_no_refund=float(p.kept_no_refund),
        pickup_at=p.pickup_at,
        hours_before_pickup=round(p.hours_before_pickup, 2),
        rules=CancelRulesOut(
            free_hours=p.rules.free_hours,
            late_fee_days=float(p.rules.late_fee_days),
            no_show_percent=p.rules.no_show_percent,
        ),
        options=[CancelOption(reason=o.reason, fee=float(o.fee), rule=o.rule) for o in p.options],
        has_contract=p.has_contract,
        contract_signed=p.contract_signed,
        open_invoices=p.open_invoices,
        booking_received=float(p.booking_received),
        deposit_received=float(p.deposit_received),
        settled_back=float(p.settled_back),
        waiting_reports=len(waiting),
        waiting_amount=float(sum(w.amount for w in waiting)),
    )
