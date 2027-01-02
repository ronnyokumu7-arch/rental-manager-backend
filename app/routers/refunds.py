"""Refunds: money the agency pays back to a client, or decides to keep.

- POST /refunds/bookings/{booking_id}       record money paid back (never more than is owed)
- POST /refunds/bookings/{booking_id}/keep  keep some or all of what's owed back (no refund), with a reason
- POST /refunds/bookings/{booking_id}/give-back  money back on a settled booking (goodwill):
                                            lowers its price by that much and records the refund
- POST /refunds/{refund_id}/void            undo either one (kept on record)
- GET  /refunds/owed                        the to-do: every booking where money is owed back
- GET  /refunds/                            money paid back (newest first), for the Payments list

Refunds are never enforced: only what the agency chooses to give back is owed.

Money going out is for the agency owner and admins. Everyone on the team can
see what is owed. Every query is pinned to the user's own agency.
"""
from datetime import datetime, timezone
from decimal import Decimal
from typing import Optional

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import AuthorizationError, BadRequestError, NotFoundError
from app.core.limiter import limiter
from app.db.database import get_db
from app.dependencies.auth import get_current_user
from app.companies.models import Company
from app.companies.payer import is_company_trip, payer
from app.models.bookings import Booking
from app.models.clients import Client
from app.models.payments import PaymentMethod
from app.models.refunds import Refund, RefundKind, RefundStatus
from app.models.users import User, UserRole
from app.services.activity_log import ActivityLogService
from app.services.booking_money import booking_money, refunds_owed

router = APIRouter(prefix="/refunds", tags=["refunds"])

# Ways that leave a transaction code the client can check.
NEEDS_REFERENCE = {PaymentMethod.mpesa, PaymentMethod.bank, PaymentMethod.airtel_money}
METHOD_LABEL = {
    PaymentMethod.mpesa: "M-Pesa",
    PaymentMethod.airtel_money: "Airtel Money",
    PaymentMethod.bank: "bank transfer",
    PaymentMethod.manual: "cash",
    PaymentMethod.card: "card",
    PaymentMethod.paypal: "PayPal",
}


class RefundCreate(BaseModel):
    amount: Decimal = Field(..., gt=0, decimal_places=2)
    method: PaymentMethod
    reference: Optional[str] = Field(default=None, max_length=100)
    reason: Optional[str] = Field(default=None, max_length=300)

    @field_validator("reference", "reason")
    @classmethod
    def _strip(cls, v: Optional[str]) -> Optional[str]:
        v = (v or "").strip()
        return v or None


class RefundKeep(BaseModel):
    amount: Decimal = Field(..., gt=0, decimal_places=2)
    reason: str = Field(..., min_length=1, max_length=300)

    @field_validator("reason")
    @classmethod
    def _strip(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("Say why the money isn't going back.")
        return v


class RefundGiveBack(RefundCreate):
    """Giving money back when none is owed: the reason goes on the invoice's discount too."""
    reason: str = Field(..., min_length=1, max_length=300)


class RefundVoid(BaseModel):
    reason: str = Field(..., min_length=1, max_length=300)

    @field_validator("reason")
    @classmethod
    def _strip(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("Say why this refund is being undone.")
        return v


class RefundOut(BaseModel):
    id: int
    booking_id: Optional[int] = None
    amount: float
    currency_code: str
    kind: str = "paid"             # "paid" back, or "kept" (no refund, by decision)
    method: Optional[str] = None
    reference: Optional[str] = None
    reason: Optional[str] = None
    status: str
    paid_at: datetime
    recorded_by_name: Optional[str] = None
    void_reason: Optional[str] = None
    voided_at: Optional[datetime] = None


class OwedRefundOut(BaseModel):
    booking_id: int
    booking_number: Optional[str] = None
    client_id: Optional[int] = None
    client_name: Optional[str] = None
    company_id: Optional[int] = None  # the company that paid: client_name is its name
    currency_code: str
    amount: float


class RefundListItem(RefundOut):
    booking_number: Optional[str] = None
    client_id: Optional[int] = None
    client_name: Optional[str] = None
    company_id: Optional[int] = None


def _require_owner_or_admin(user: User) -> None:
    if not (user.role == UserRole.tenant_admin or getattr(user, "is_tenant_owner", False)):
        raise AuthorizationError(
            title="Owners and Admins Only",
            message="Only the agency owner or an admin can record, keep or undo money owed back to a client.",
        )


def refund_out(refund: Refund, recorded_by_name: Optional[str] = None) -> RefundOut:
    return RefundOut(
        id=refund.id,
        booking_id=refund.booking_id,
        amount=float(refund.amount),
        currency_code=refund.currency_code,
        kind=getattr(refund.kind, "value", refund.kind) or "paid",
        method=getattr(refund.method, "value", refund.method) if refund.method else None,
        reference=refund.reference,
        reason=refund.reason,
        status=getattr(refund.status, "value", refund.status),
        paid_at=refund.paid_at,
        recorded_by_name=recorded_by_name,
        void_reason=refund.void_reason,
        voided_at=refund.voided_at,
    )


def _money_text(currency: str, amount: Decimal) -> str:
    return f"{currency} {amount:,.2f}".replace(".00", "")


async def _client_name(db: AsyncSession, booking: Booking) -> Optional[str]:
    """Who the money goes back to: the company that paid, else the client."""
    if is_company_trip(booking):
        return payer(booking, None).name
    return (
        await db.execute(
            select(Client.full_name).where(Client.id == booking.client_id, Client.tenant_id == booking.tenant_id)
        )
    ).scalar_one_or_none()


@router.get("/owed", response_model=list[OwedRefundOut])
@limiter.limit("60/minute")
async def list_refunds_owed(
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    if current_user.tenant_id is None:
        return []
    return [
        OwedRefundOut(
            booking_id=r.booking_id,
            booking_number=r.booking_number,
            client_id=r.client_id,
            client_name=r.client_name,
            company_id=r.company_id,
            currency_code=r.currency,
            amount=float(r.amount),
        )
        for r in await refunds_owed(db, current_user.tenant_id)
    ]


@router.get("/", response_model=list[RefundListItem])
@limiter.limit("60/minute")
async def list_refunds(
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Money that went back to clients (undone ones too, marked void), newest first.
    Decisions to keep money are left out: no money moved. Everyone on the team can see it,
    like payments."""
    if current_user.tenant_id is None:
        return []
    tenant_id = current_user.tenant_id
    rows = (
        await db.execute(
            select(Refund, Booking.booking_number, Client.id, Client.full_name, User.full_name, Company.id, Company.name)
            .outerjoin(Booking, (Booking.id == Refund.booking_id) & (Booking.tenant_id == tenant_id))
            .outerjoin(Client, (Client.id == Booking.client_id) & (Client.tenant_id == tenant_id))
            .outerjoin(Company, (Company.id == Booking.company_id) & (Company.tenant_id == tenant_id))
            .outerjoin(User, User.id == Refund.recorded_by)
            .where(Refund.tenant_id == tenant_id, Refund.kind == RefundKind.paid)
            .order_by(Refund.paid_at.desc(), Refund.id.desc())
            .limit(500)
        )
    ).all()
    return [
        RefundListItem(
            **refund_out(refund, recorder).model_dump(),
            booking_number=number,
            client_id=None if company_id else client_id,
            client_name=company_name or client_name,
            company_id=company_id,
        )
        for refund, number, client_id, client_name, recorder, company_id, company_name in rows
    ]


@router.post("/bookings/{booking_id}", response_model=RefundOut, status_code=201)
@limiter.limit("20/minute")
async def record_refund(
    request: Request,
    booking_id: int,
    payload: RefundCreate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    _require_owner_or_admin(current_user)
    # Lock the booking so two people can't pay the same money back at once.
    booking = (
        await db.execute(
            select(Booking)
            .where(Booking.id == booking_id, Booking.tenant_id == current_user.tenant_id)
            .with_for_update()
        )
    ).scalars().first()
    if not booking:
        raise NotFoundError(title="Booking Not Found", message="This booking couldn't be found.")

    money = await booking_money(db, booking)
    if money.refund_owed <= 0:
        raise BadRequestError(
            title="Nothing to Pay Back",
            message="This client isn't owed any money back on this booking.",
        )
    if payload.amount > money.refund_owed:
        raise BadRequestError(
            title="More Than Is Owed",
            message=(
                f"Only {_money_text(money.currency, money.refund_owed)} is owed back to the client, "
                f"so you can't record {_money_text(money.currency, payload.amount)}."
            ),
        )
    if payload.method in NEEDS_REFERENCE and not payload.reference:
        raise BadRequestError(
            title="Transaction Code Needed",
            message=f"Add the {METHOD_LABEL[payload.method]} transaction code so the client can check the refund.",
        )

    from app.services.refund_decisions import deposit_part_for

    now = datetime.now(timezone.utc)
    refund = Refund(
        tenant_id=booking.tenant_id,
        booking_id=booking.id,
        kind=RefundKind.paid,
        amount=payload.amount,
        deposit_part=await deposit_part_for(db, booking, payload.amount, RefundKind.paid, money),
        currency_code=money.currency,
        method=payload.method,
        reference=payload.reference,
        reason=payload.reason,
        status=RefundStatus.completed,
        paid_at=now,
        recorded_by=current_user.id,
        created_by=current_user.id,
    )
    db.add(refund)
    await db.flush()

    client = await _client_name(db, booking)
    amount_text = _money_text(money.currency, payload.amount)
    left = money.refund_owed - payload.amount
    headline = (
        f"{amount_text} paid back to {client or 'the client'} by {METHOD_LABEL[payload.method]}"
        + (f" ({payload.reference})" if payload.reference else "")
        + (f". Still to pay back: {_money_text(money.currency, left)}." if left > 0 else ". Nothing more is owed back.")
    )
    await ActivityLogService.log(
        db=db,
        tenant_id=booking.tenant_id,
        user_id=current_user.id,
        action="refund_recorded",
        label="Money Paid Back",
        target_type="refund",
        target_id=refund.id,
        summary={
            "headline": headline,
            "amount": amount_text,
            "reference": payload.reference,
            "booking_number": booking.booking_number,
            "client_name": client,
            "reason": payload.reason,
        },
        details={"amount": str(payload.amount), "method": payload.method.value, "booking_id": booking.id},
        priority=3,
    )
    await db.commit()
    await db.refresh(refund)
    return refund_out(refund, current_user.full_name)


@router.post("/bookings/{booking_id}/give-back", response_model=RefundOut, status_code=201)
@limiter.limit("20/minute")
async def give_back(
    request: Request,
    booking_id: int,
    payload: RefundGiveBack,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Money back on a booking that is settled (user decision 2027-01-01): a late car, a
    complaint. The booking's invoice is lowered by the amount, as a discount with the
    reason, and the refund is recorded in the same save, so the money still adds up: the
    invoice shows what the client really paid for. A signed contract isn't sent again
    for this: it is money given back, not a new deal."""
    from app.models.invoices import Invoice, InvoiceStatus
    from app.services.cache import invalidate_booking_cache, invalidate_invoice_cache
    from app.services.invoices import set_invoice_total
    from app.services.refund_decisions import deposit_part_for

    _require_owner_or_admin(current_user)
    booking = (
        await db.execute(
            select(Booking)
            .where(Booking.id == booking_id, Booking.tenant_id == current_user.tenant_id)
            .with_for_update()
        )
    ).scalars().first()
    if not booking:
        raise NotFoundError(title="Booking Not Found", message="This booking couldn't be found.")
    if getattr(booking.status, "value", booking.status) == "cancelled":
        raise BadRequestError(
            title="Booking Cancelled",
            message="This booking was cancelled: what goes back was settled when it was cancelled.",
        )
    money = await booking_money(db, booking)
    if money.refund_owed > 0:
        raise BadRequestError(
            title="Money Already Owed Back",
            message=(
                f"{_money_text(money.currency, money.refund_owed)} is already owed back to the client. "
                "Record that refund first."
            ),
        )
    if money.client_owes > 0:
        raise BadRequestError(
            title="Client Still Owes",
            message=(
                f"The client still owes {_money_text(money.currency, money.client_owes)}. "
                "To take money off, lower the price on the invoice instead."
            ),
        )
    if payload.method in NEEDS_REFERENCE and not payload.reference:
        raise BadRequestError(
            title="Transaction Code Needed",
            message=f"Add the {METHOD_LABEL[payload.method]} transaction code so the client can check the refund.",
        )
    # The booking's own invoice (or an extension) that holds the most money takes the discount.
    invoice = (
        await db.execute(
            select(Invoice)
            .where(
                Invoice.booking_id == booking.id,
                Invoice.tenant_id == booking.tenant_id,
                Invoice.doc_type == "invoice",
                Invoice.invoice_kind.in_(("booking", "extension")),
                Invoice.status != InvoiceStatus.void,
                Invoice.amount_paid > 0,
            )
            .order_by(Invoice.amount_paid.desc(), Invoice.id)
            .with_for_update()
        )
    ).scalars().first()
    most = min(Decimal(invoice.amount_due or 0), Decimal(invoice.amount_paid or 0)) if invoice else Decimal(0)
    if most <= 0:
        raise BadRequestError(
            title="Nothing to Give Back",
            message="No money has been paid on this booking's invoice, so there is nothing to give back.",
        )
    if payload.amount > most:
        raise BadRequestError(
            title="More Than Was Paid",
            message=f"You can give back at most {_money_text(money.currency, most)} on invoice {invoice.invoice_number}.",
        )

    new_total = Decimal(invoice.amount_due) - payload.amount
    set_invoice_total(invoice, booking, new_total, payload.reason, below_paid_ok=True)
    await db.flush()          # sessions here don't flush by themselves
    after = await booking_money(db, booking)
    if after.refund_owed < payload.amount:   # never: the lower price leaves exactly that overpaid
        raise BadRequestError(
            title="Couldn't Give Money Back",
            message="The booking's money didn't add up for this. Nothing was changed.",
        )

    refund = Refund(
        tenant_id=booking.tenant_id,
        booking_id=booking.id,
        kind=RefundKind.paid,
        amount=payload.amount,
        deposit_part=await deposit_part_for(db, booking, payload.amount, RefundKind.paid, after),
        currency_code=after.currency,
        method=payload.method,
        reference=payload.reference,
        reason=payload.reason,
        status=RefundStatus.completed,
        paid_at=datetime.now(timezone.utc),
        recorded_by=current_user.id,
        created_by=current_user.id,
    )
    db.add(refund)
    await db.flush()

    client = await _client_name(db, booking)
    amount_text = _money_text(after.currency, payload.amount)
    await ActivityLogService.log(
        db=db,
        tenant_id=booking.tenant_id,
        user_id=current_user.id,
        action="refund_recorded",
        label="Money Given Back",
        target_type="refund",
        target_id=refund.id,
        summary={
            "headline": (
                f"{amount_text} given back to {client or 'the client'} by {METHOD_LABEL[payload.method]}"
                + (f" ({payload.reference})" if payload.reference else "")
                + f": {payload.reason}. Invoice {invoice.invoice_number} now charges "
                + f"{_money_text(after.currency, new_total)}."
            ),
            "amount": amount_text,
            "reference": payload.reference,
            "booking_number": booking.booking_number,
            "client_name": client,
            "reason": payload.reason,
        },
        details={
            "amount": str(payload.amount), "method": payload.method.value, "booking_id": booking.id,
            "invoice_id": invoice.id, "goodwill": True,
        },
        priority=3,
    )
    await db.commit()
    await invalidate_invoice_cache(booking.tenant_id)
    await invalidate_booking_cache(booking.tenant_id)
    await db.refresh(refund)
    return refund_out(refund, current_user.full_name)


@router.post("/bookings/{booking_id}/keep", response_model=RefundOut, status_code=201)
@limiter.limit("20/minute")
async def keep_instead_of_refund(
    request: Request,
    booking_id: int,
    payload: RefundKeep,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """The agency keeps some or all of what is owed back (agreed with the client)."""
    from app.services.refund_decisions import keep_overpaid

    _require_owner_or_admin(current_user)
    booking = (
        await db.execute(
            select(Booking)
            .where(Booking.id == booking_id, Booking.tenant_id == current_user.tenant_id)
            .with_for_update()
        )
    ).scalars().first()
    if not booking:
        raise NotFoundError(title="Booking Not Found", message="This booking couldn't be found.")
    money = await booking_money(db, booking)
    if money.refund_owed <= 0:
        raise BadRequestError(
            title="Nothing to Pay Back",
            message="This client isn't owed any money back on this booking.",
        )
    if payload.amount > money.refund_owed:
        raise BadRequestError(
            title="More Than Is Owed",
            message=(
                f"Only {_money_text(money.currency, money.refund_owed)} is owed back, "
                f"so you can't keep {_money_text(money.currency, payload.amount)}."
            ),
        )
    row = await keep_overpaid(db, booking, payload.amount, reason=payload.reason, user_id=current_user.id)
    amount_text = _money_text(money.currency, payload.amount)
    left = money.refund_owed - payload.amount
    await ActivityLogService.log(
        db=db,
        tenant_id=booking.tenant_id,
        user_id=current_user.id,
        action="refund_kept",
        label="Kept, No Refund",
        target_type="refund",
        target_id=row.id,
        summary={
            "headline": (
                f"{amount_text} kept, no refund: {payload.reason}."
                + (f" Still to pay back: {_money_text(money.currency, left)}." if left > 0 else " Nothing is owed back.")
            ),
            "amount": amount_text,
            "reason": payload.reason,
            "booking_number": booking.booking_number,
        },
        details={"amount": str(payload.amount), "booking_id": booking.id},
        priority=3,
    )
    await db.commit()
    await db.refresh(row)
    return refund_out(row, current_user.full_name)


@router.post("/{refund_id}/void", response_model=RefundOut)
@limiter.limit("20/minute")
async def void_refund(
    request: Request,
    refund_id: int,
    payload: RefundVoid,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    _require_owner_or_admin(current_user)
    refund = (
        await db.execute(
            select(Refund)
            .where(Refund.id == refund_id, Refund.tenant_id == current_user.tenant_id)
            .with_for_update()
        )
    ).scalars().first()
    if not refund:
        raise NotFoundError(title="Refund Not Found", message="This refund couldn't be found.")
    if refund.status == RefundStatus.void:
        raise BadRequestError(title="Already Undone", message="This refund was already undone.")

    refund.status = RefundStatus.void
    refund.voided_at = datetime.now(timezone.utc)
    refund.voided_by = current_user.id
    refund.void_reason = payload.reason

    amount_text = _money_text(refund.currency_code, Decimal(refund.amount))
    await ActivityLogService.log(
        db=db,
        tenant_id=refund.tenant_id,
        user_id=current_user.id,
        action="refund_voided",
        label="Kept Money Undone" if refund.kind == RefundKind.kept else "Refund Undone",
        target_type="refund",
        target_id=refund.id,
        summary={
            "headline": (
                f"Decision to keep {amount_text} undone: {payload.reason}. That money counts as owed back again."
                if refund.kind == RefundKind.kept
                else f"{amount_text} refund undone: {payload.reason}. That money counts as owed back again."
            ),
            "amount": amount_text,
            "reference": refund.reference,
            "reason": payload.reason,
            "status": "void",
        },
        details={"amount": str(refund.amount), "booking_id": refund.booking_id},
        priority=3,
    )
    await db.commit()
    await db.refresh(refund)
    recorder = None
    if refund.recorded_by:
        recorder = (
            await db.execute(select(User.full_name).where(User.id == refund.recorded_by))
        ).scalar_one_or_none()
    return refund_out(refund, recorder)
