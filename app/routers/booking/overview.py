"""One booking at a glance, for the agency's booking page.

Read-only. Gathers what the page needs beside the booking itself: its contract
(signing and handover), its invoices, payments and refunds, the money story
(app/services/booking_money.py), what still blocks the trip
from starting (the SAME check Start trip runs), and its history.

Same access as opening the booking; every query is pinned to the booking's
own agency.
"""
import logging
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Optional

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel
from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.companies import service as companies, terms as company_terms
from app.core.limiter import limiter
from app.db.database import get_db
from app.dependencies.auth import get_current_user
from app.models.activity_log import ActivityLog
from app.models.bookings import Booking, BookingStatus
from app.models.clients import Client, ClientStatus
from app.models.booking_charges import CHARGE_LABELS, BookingCharge
from app.models.contracts import Contract
from app.services.contract_versions import versions_for
from app.models.invoices import Invoice
from app.models.payments import Payment
from app.models.refunds import Refund
from app.models.users import User
from app.models.vehicles import Vehicle, VehicleStatus
from app.services.booking_lifecycle import BookingLifecycleService
from app.services.booking_money import booking_money
from app.routers.refunds import RefundOut, refund_out
from ._helpers import get_authorized_booking_async

logger = logging.getLogger(__name__)

router = APIRouter()

HISTORY_LIMIT = 50


class OverviewContractVersion(BaseModel):
    version: int
    pickup_at: Optional[datetime] = None
    return_at: Optional[datetime] = None
    total_amount: Optional[Decimal] = None
    currency_code: str
    client_signed_at: Optional[datetime] = None
    replaced_at: datetime
    reason: Optional[str] = None
    # "expired" (a newer version replaced it) or "cancelled"; its original kept?
    status: str = "expired"
    has_original: bool = False


class OverviewContract(BaseModel):
    id: int
    contract_number: str
    status: str
    signed_by_client: bool
    client_signed_at: Optional[datetime] = None
    signed_at: Optional[datetime] = None
    handover_needed: bool
    handover_signed_at: Optional[datetime] = None
    share_link_active: bool
    has_pdf: bool
    version: int = 1
    # Earlier versions the client signed before the dates changed, newest first.
    versions: list[OverviewContractVersion] = []
    # The version as it stands: "valid", "awaiting_signature" or "cancelled", and
    # whether its signed original is kept (app/services/contract_originals.py).
    version_status: str = "awaiting_signature"
    has_original: bool = False
    # Signed before originals were kept: there is none to show.
    signed_before_originals: bool = False


class OverviewInvoice(BaseModel):
    id: int
    invoice_number: str
    status: str
    doc_type: str
    invoice_kind: str
    amount_due: float
    amount_paid: float
    balance: float
    currency_code: str
    due_date: Optional[datetime] = None
    paid_at: Optional[datetime] = None
    share_link_active: bool
    created_at: Optional[datetime] = None


class OverviewPayment(BaseModel):
    id: int
    invoice_id: int
    amount: float
    currency_code: str
    method: str
    reference: Optional[str] = None
    status: str
    paid_at: Optional[datetime] = None
    created_at: Optional[datetime] = None
    # The client reported it from their invoice link (no staff member recorded it).
    reported_by_client: bool
    # Why the agency turned a reported payment down, if it did.
    rejected_reason: Optional[str] = None


class OverviewReceipt(BaseModel):
    """A receipt kept as its original (the first print): one payment's, or the paid
    invoice's. Status now: valid, replaced or cancelled (see receipt_originals)."""
    id: int
    invoice_id: int
    payment_id: Optional[int] = None
    kind: str
    receipt_no: str
    amount: float
    issued_at: Optional[datetime] = None
    status: str


REJECTED_PREFIX = "Not accepted by the agency: "
# Written by the client's invoice link when they report a payment (kept after it's confirmed).
CLIENT_REPORT_NOTE = "Self-reported by client"


def _rejected_reason(notes: Optional[str]) -> Optional[str]:
    for line in reversed((notes or "").splitlines()):
        if line.startswith(REJECTED_PREFIX):
            return line[len(REJECTED_PREFIX):]
    return None


class OverviewCompanyTerms(BaseModel):
    signed: bool
    signed_at: Optional[datetime] = None
    allowed_reason: Optional[str] = None
    allowed_by_name: Optional[str] = None
    allowed_at: Optional[datetime] = None


class OverviewReadiness(BaseModel):
    """What Start trip needs. `blockers` lists the unmet ones, in the order
    Start trip reports them: contract, handover, payment, company_terms, client, vehicle."""
    contract_signed: bool
    handover_needed: bool
    handover_signed: bool
    payment_recorded: bool
    client_active: bool
    vehicle_available: bool
    # Only on a trip a company pays for: its terms, or the exception an admin made.
    company_terms: Optional[OverviewCompanyTerms] = None
    blockers: list[str]


class OverviewEvent(BaseModel):
    id: int
    action: str
    label: str
    target_type: Optional[str] = None
    actor_name: Optional[str] = None
    summary: Optional[dict[str, Any]] = None
    created_at: datetime


class OverviewMoney(BaseModel):
    """refund_owed: owed back to the client; client_owes: still to collect. balance = client_owes − refund_owed."""
    currency_code: str
    charged: float
    received: float
    refunded: float
    # Overpaid money the agency decided to keep (no refund).
    kept_no_refund: float = 0
    balance: float
    refund_owed: float
    client_owes: float
    # What the booking itself costs (no deposit, no extra charges).
    rent: float = 0
    # Deposit asked (its invoice) and paid; extra charges billed above the deposit.
    deposit_asked: float = 0
    deposit_paid: float = 0
    extras: float = 0
    # The booking without its deposit (the deposit is its own pot: overpaid
    # rent never pays it). Both refund_owed and client_owes can be above 0.
    booking_charged: float = 0
    booking_received: float = 0
    deposit_received: float = 0
    # Original price + price change - discount = what the booking costs now.
    original_price: float = 0
    price_change: float = 0
    discount: float = 0


class OverviewCharge(BaseModel):
    id: int
    kind: str
    label: str
    amount: float
    note: Optional[str] = None
    status: str
    added_by_name: Optional[str] = None
    created_at: datetime
    void_reason: Optional[str] = None


class OverviewCheckIn(BaseModel):
    """The trip's close-out: readings, deposit, extra charges."""
    deposit_amount: float = 0
    pickup_mileage: Optional[int] = None
    return_mileage: Optional[int] = None
    km_driven: Optional[int] = None
    checked_in_at: Optional[datetime] = None
    checked_in_by_name: Optional[str] = None
    note: Optional[str] = None
    charges: list[OverviewCharge] = []


class BookingOverviewOut(BaseModel):
    contract: Optional[OverviewContract] = None
    invoices: list[OverviewInvoice]
    payments: list[OverviewPayment]
    refunds: list[RefundOut] = []
    receipts: list[OverviewReceipt] = []
    money: Optional[OverviewMoney] = None
    readiness: OverviewReadiness
    history: list[OverviewEvent]
    checkin: Optional[OverviewCheckIn] = None


def _link_active(token: Optional[str], expires_at: Optional[datetime], now: datetime) -> bool:
    return bool(token) and (expires_at is None or expires_at > now)


def _money(value: Optional[Decimal]) -> float:
    return float(value or 0)


async def _company_terms(db: AsyncSession, booking: Booking) -> Optional[OverviewCompanyTerms]:
    if booking.company_id is None:
        return None
    signed = await company_terms.in_force(db, await companies.load(db, booking.tenant_id, booking.company_id))
    allowed_by = None
    if booking.company_terms_waived_by:
        allowed_by = (
            await db.execute(select(User.full_name).where(User.id == booking.company_terms_waived_by))
        ).scalar_one_or_none()
    return OverviewCompanyTerms(
        signed=signed is not None, signed_at=signed.signed_at if signed else None,
        allowed_reason=booking.company_terms_waived_reason, allowed_by_name=allowed_by,
        allowed_at=booking.company_terms_waived_at,
    )


@router.get("/{booking_id}/overview", response_model=BookingOverviewOut)
@limiter.limit("60/minute")
async def booking_overview(
    request: Request,
    booking_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    booking: Booking = await get_authorized_booking_async(booking_id, current_user, db)
    tenant_id = booking.tenant_id
    now = datetime.now(timezone.utc)

    contract = (
        await db.execute(
            select(Contract).where(Contract.booking_id == booking.id, Contract.tenant_id == tenant_id)
        )
    ).scalars().first()
    contract_old_versions = await versions_for(db, contract) if contract else []
    from app.services import contract_originals
    contract_states = {v["version"]: v for v in await contract_originals.versions(db, contract)} if contract else {}

    invoices = (
        await db.execute(
            select(Invoice)
            .where(Invoice.booking_id == booking.id, Invoice.tenant_id == tenant_id)
            .order_by(Invoice.id)
        )
    ).scalars().all()
    invoice_ids = [inv.id for inv in invoices]
    from app.services import receipt_originals
    receipts = []
    try:
        # Its own savepoint: a problem here never takes the booking page down with it.
        async with db.begin_nested():
            receipts = [r for inv in invoices for r in await receipt_originals.receipts(db, inv)]
    except Exception:
        logger.exception("Could not load the kept receipts of booking %s", booking.id)

    payments = []
    if invoice_ids:
        payments = (
            await db.execute(
                select(Payment)
                .where(Payment.invoice_id.in_(invoice_ids), Payment.tenant_id == tenant_id)
                .order_by(Payment.created_at.desc(), Payment.id.desc())
            )
        ).scalars().all()

    refund_rows = (
        await db.execute(
            select(Refund, User.full_name)
            .outerjoin(User, User.id == Refund.recorded_by)
            .where(Refund.booking_id == booking.id, Refund.tenant_id == tenant_id)
            .order_by(Refund.paid_at.desc(), Refund.id.desc())
        )
    ).all()
    money = await booking_money(db, booking)
    charge_rows = (
        await db.execute(
            select(BookingCharge, User.full_name)
            .outerjoin(User, User.id == BookingCharge.added_by)
            .where(BookingCharge.booking_id == booking.id, BookingCharge.tenant_id == tenant_id)
            .order_by(BookingCharge.id)
        )
    ).all()
    checked_in_by_name = None
    if booking.checked_in_by:
        checked_in_by_name = (
            await db.execute(select(User.full_name).where(User.id == booking.checked_in_by))
        ).scalar_one_or_none()

    # ── Start-trip readiness: the very check Start trip runs, plus its two
    #    later checks (client active, car available). ─────────────────────
    issues = await BookingLifecycleService._start_preconditions(db, booking)
    client = (
        await db.execute(select(Client).where(Client.id == booking.client_id, Client.tenant_id == tenant_id))
    ).scalars().first()
    vehicle = (
        await db.execute(select(Vehicle).where(Vehicle.id == booking.vehicle_id, Vehicle.tenant_id == tenant_id))
    ).scalars().first()
    client_active = bool(client) and client.status == ClientStatus.active
    # A running trip holds its own car ("rented"), so the car counts as ready.
    vehicle_available = bool(vehicle) and (
        vehicle.status == VehicleStatus.available or booking.status == BookingStatus.active
    )
    handover_needed = bool(contract and contract.handover_items)
    blockers = list(issues)
    if not client_active:
        blockers.append("client")
    if not vehicle_available:
        blockers.append("vehicle")
    readiness = OverviewReadiness(
        contract_signed="contract" not in issues,
        handover_needed=handover_needed,
        handover_signed=bool(contract and contract.handover_signed_at),
        payment_recorded="payment" not in issues,
        client_active=client_active,
        vehicle_available=vehicle_available,
        company_terms=await _company_terms(db, booking),
        blockers=blockers,
    )

    # ── History: entries about this booking, its contract, invoices, payments ─
    targets = [and_(ActivityLog.target_type == "booking", ActivityLog.target_id == booking.id)]
    if contract:
        targets.append(and_(ActivityLog.target_type == "contract", ActivityLog.target_id == contract.id))
    if invoice_ids:
        targets.append(and_(ActivityLog.target_type == "invoice", ActivityLog.target_id.in_(invoice_ids)))
    payment_ids = [p.id for p in payments]
    if payment_ids:
        targets.append(and_(ActivityLog.target_type == "payment", ActivityLog.target_id.in_(payment_ids)))
    refund_ids = [r.id for r, _ in refund_rows]
    if refund_ids:
        targets.append(and_(ActivityLog.target_type == "refund", ActivityLog.target_id.in_(refund_ids)))
    rows = (
        await db.execute(
            select(ActivityLog, User.full_name)
            .outerjoin(User, User.id == ActivityLog.user_id)
            .where(ActivityLog.tenant_id == tenant_id, or_(*targets))
            .order_by(ActivityLog.created_at.desc(), ActivityLog.id.desc())
            .limit(HISTORY_LIMIT)
        )
    ).all()
    history = [
        OverviewEvent(
            id=log.id,
            action=log.action,
            label=log.label or log.action.replace("_", " ").title(),
            target_type=log.target_type,
            actor_name=actor,
            summary=log.summary or {},
            created_at=log.created_at,
        )
        for log, actor in rows
    ]

    return BookingOverviewOut(
        contract=OverviewContract(
            id=contract.id,
            contract_number=contract.contract_number,
            status=getattr(contract.status, "value", contract.status),
            signed_by_client=bool(contract.signed_by_client),
            client_signed_at=contract.client_signed_at,
            signed_at=contract.signed_at,
            handover_needed=handover_needed,
            handover_signed_at=contract.handover_signed_at,
            share_link_active=_link_active(contract.share_token, contract.share_token_expires_at, now),
            has_pdf=bool(contract.pdf_path),
            version=contract.version or 1,
            version_status=contract_states[contract.version or 1]["status"],
            has_original=contract_states[contract.version or 1]["has_original"],
            signed_before_originals=bool(contract.signed_by_client) and not contract.template,
            versions=[
                OverviewContractVersion(
                    version=v.version,
                    pickup_at=v.pickup_at,
                    return_at=v.return_at,
                    total_amount=v.total_amount,
                    currency_code=v.currency_code,
                    client_signed_at=v.client_signed_at,
                    replaced_at=v.created_at,
                    reason=v.reason,
                    status=contract_states.get(v.version, {}).get("status", "expired"),
                    has_original=contract_states.get(v.version, {}).get("has_original", False),
                )
                for v in contract_old_versions
            ],
        ) if contract else None,
        invoices=[
            OverviewInvoice(
                id=inv.id,
                invoice_number=inv.invoice_number,
                status=getattr(inv.status, "value", inv.status),
                doc_type=inv.doc_type,
                invoice_kind=inv.invoice_kind,
                amount_due=_money(inv.amount_due),
                amount_paid=_money(inv.amount_paid),
                balance=float(inv.remaining_balance),
                currency_code=inv.currency_code,
                due_date=inv.due_date,
                paid_at=inv.paid_at,
                share_link_active=_link_active(inv.share_token, inv.share_token_expires_at, now),
                created_at=inv.created_at,
            )
            for inv in invoices
        ],
        payments=[
            OverviewPayment(
                id=p.id,
                invoice_id=p.invoice_id,
                amount=_money(p.amount),
                currency_code=p.currency_code,
                method=getattr(p.method, "value", p.method),
                reference=p.reference,
                status=getattr(p.status, "value", p.status),
                paid_at=p.paid_at,
                created_at=p.created_at,
                reported_by_client=p.recorded_by is None or (p.notes or "").startswith(CLIENT_REPORT_NOTE),
                rejected_reason=_rejected_reason(p.notes),
            )
            for p in payments
        ],
        refunds=[refund_out(r, name) for r, name in refund_rows],
        receipts=[
            OverviewReceipt(
                id=r["original"].id,
                invoice_id=r["original"].invoice_id,
                payment_id=r["original"].payment_id,
                kind=r["original"].kind,
                receipt_no=r["original"].receipt_no,
                amount=_money(r["original"].amount),
                issued_at=r["original"].issued_at,
                status=r["status"],
            )
            for r in receipts
        ],
        money=OverviewMoney(
            currency_code=money.currency,
            charged=_money(money.charged),
            received=_money(money.received),
            refunded=_money(money.refunded),
            kept_no_refund=_money(money.kept_no_refund),
            balance=_money(money.balance),
            refund_owed=_money(money.refund_owed),
            client_owes=_money(money.client_owes),
            rent=_money(money.rent),
            deposit_asked=_money(money.deposit_asked),
            deposit_paid=_money(money.deposit_paid),
            extras=_money(money.extras),
            booking_charged=_money(money.booking_charged),
            booking_received=_money(money.booking_received),
            deposit_received=_money(money.deposit_received),
            original_price=_money(money.original_price),
            price_change=_money(money.price_change),
            discount=_money(money.discount),
        ),
        readiness=readiness,
        history=history,
        checkin=OverviewCheckIn(
            deposit_amount=_money(booking.deposit_amount),
            pickup_mileage=booking.pickup_mileage,
            return_mileage=booking.return_mileage,
            km_driven=(booking.return_mileage - booking.pickup_mileage)
            if booking.return_mileage is not None and booking.pickup_mileage is not None
            else None,
            checked_in_at=booking.checked_in_at,
            checked_in_by_name=checked_in_by_name,
            note=booking.check_in_note,
            charges=[
                OverviewCharge(
                    id=c.id,
                    kind=getattr(c.kind, "value", c.kind),
                    label=CHARGE_LABELS.get(getattr(c.kind, "value", c.kind), "Charge"),
                    amount=_money(c.amount),
                    note=c.note,
                    status=getattr(c.status, "value", c.status),
                    added_by_name=name,
                    created_at=c.created_at,
                    void_reason=c.void_reason,
                )
                for c, name in charge_rows
            ],
        ),
    )
