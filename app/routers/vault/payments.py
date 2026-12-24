# app/routers/vault/payments.py
"""
Vault Payments — list, restore, and delete payment records.

Money rules (2026-12-23):
- Restoring a voided payment puts its money back on the invoice (it must still
  fit what's owed, and the invoice can't be void).
- Only void or turned-down payments can be deleted, never a completed one: a
  completed payment is the proof that money arrived. Void it first.
- Restore and delete are for the agency owner and admins only.

✅ ERROR SYSTEM: typed AppException subclasses (app.core.errors).
"""
from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from decimal import Decimal
from datetime import datetime, timezone

from app.core.errors import AuthorizationError, BadRequestError, NotFoundError
from app.core.limiter import limiter
from app.db.database import get_db
from app.dependencies.auth import get_current_user
from app.models.bookings import Booking
from app.models.invoices import Invoice, InvoiceStatus
from app.models.payments import Payment, PaymentStatus
from app.models.users import User, UserRole
from app.schemas.pagination import PaginatedResponse, paginate_items
from app.schemas.payment import PaymentOut
from app.services.payment_references import assert_reference_free_for_agency
from app.services.activity_log import ActivityLogService
from app.services.cache import invalidate_invoice_cache, invalidate_payment_cache

router = APIRouter(prefix="/payments", tags=["vault-payments"])


def _require_owner_or_admin(user: User) -> None:
    if not (user.role == UserRole.tenant_admin or getattr(user, "is_tenant_owner", False)):
        raise AuthorizationError(
            title="Owners and Admins Only",
            message="Only the agency owner or an admin can restore or delete payment records.",
        )

@router.get("", response_model=PaginatedResponse[PaymentOut])
@limiter.limit("60/minute")
async def list_vault_payments(
    request: Request,
    search: str = Query(None),
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    # Fetch payments that are completed (history) OR voided (graveyard).
    # (There is no "refunded" payment status: refunds get their own records.)
    stmt = select(Payment).options(
        selectinload(Payment.invoice)
        .selectinload(Invoice.booking)
        .selectinload(Booking.client)
    ).where(
        Payment.tenant_id == current_user.tenant_id,
        or_(
            Payment.status == PaymentStatus.completed,
            Payment.status == PaymentStatus.void
        )
    )
    
    if search:
        search_lower = f"%{search.lower()}%"
        # Search by reference code or notes (invoice number is handled by the computed field, 
        # but we can't easily search it here without a join, so we stick to payment fields)
        stmt = stmt.where(
            Payment.reference.ilike(search_lower) |
            Payment.notes.ilike(search_lower)
        )
        
    # Sort by most recently paid/updated first
    stmt = stmt.order_by(Payment.paid_at.desc().nullslast(), Payment.created_at.desc())
    
    result = await db.execute(stmt)
    payments = result.scalars().unique().all()
    return paginate_items(payments, total=len(payments), page=page, page_size=page_size)

@router.post("/{payment_id}/restore", response_model=PaymentOut)
@limiter.limit("10/minute")
async def restore_vault_payment(
    request: Request,
    payment_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    _require_owner_or_admin(current_user)
    stmt = select(Payment).where(
        Payment.id == payment_id,
        Payment.tenant_id == current_user.tenant_id
    ).with_for_update()
    payment = (await db.execute(stmt)).scalars().first()
    if not payment:
        raise NotFoundError(
            title="Payment Not Found",
            message="Payment not found in vault.",
        )
    if payment.status != PaymentStatus.void:
        raise BadRequestError(
            title="Nothing to Restore",
            message="Only a voided payment can be restored.",
        )

    # The money goes back on its invoice, exactly as when it was first recorded.
    invoice = (await db.execute(
        select(Invoice).where(
            Invoice.id == payment.invoice_id,
            Invoice.tenant_id == current_user.tenant_id,
        ).with_for_update()
    )).scalars().first()
    if not invoice:
        raise NotFoundError(
            title="Linked Invoice Missing",
            message="The invoice this payment belonged to couldn't be found, so it can't be restored.",
        )
    if invoice.status == InvoiceStatus.void:
        raise BadRequestError(
            title="Invoice Is Void",
            message="This payment's invoice was voided, so the payment can't be restored onto it.",
        )
    # Its reference may have been used again while it was voided.
    await assert_reference_free_for_agency(
        db, current_user.tenant_id, payment.reference, exclude_payment_id=payment.id
    )

    remaining = (invoice.amount_due or Decimal("0")) - (invoice.amount_paid or Decimal("0"))
    if payment.amount > remaining:
        raise BadRequestError(
            title="Invoice Already Paid",
            message=f"Only {remaining} {invoice.currency_code} is still owed on this invoice, so this {payment.amount} payment can't be restored. Record the right amount instead.",
        )
    new_paid = (invoice.amount_paid or Decimal("0")) + payment.amount
    invoice.amount_paid = new_paid
    if new_paid >= (invoice.amount_due or Decimal("0")):
        invoice.status = InvoiceStatus.paid
        invoice.paid_at = invoice.paid_at or datetime.now(timezone.utc)
    else:
        invoice.status = InvoiceStatus.partially_paid
    payment.status = PaymentStatus.completed
    note = f"Restored from the vault by user {current_user.id}"
    payment.notes = f"{payment.notes}\n{note}".strip() if payment.notes else note

    await db.commit()
    await db.refresh(payment)

    # ✅ Invalidate payment cache so it appears in active lists
    await invalidate_payment_cache(current_user.tenant_id)
    await invalidate_invoice_cache(current_user.tenant_id)
    
    # ✅ Log the restore action
    await ActivityLogService.log(
        db=db, tenant_id=current_user.tenant_id, user_id=current_user.id,
        action="restore_payment", target_type="payment", target_id=payment.id,
        details={"reference": payment.reference, "amount": str(payment.amount)}
    )
    await db.commit()  # Commit the activity log flush

    # Reload with the invoice → booking → client chain the response needs
    # (lazy loading after commit would crash the response in async mode).
    return (await db.execute(
        select(Payment)
        .options(selectinload(Payment.invoice).selectinload(Invoice.booking).selectinload(Booking.client))
        .where(Payment.id == payment.id, Payment.tenant_id == current_user.tenant_id)
        .execution_options(populate_existing=True)
    )).scalars().first()

@router.delete("/{payment_id}", status_code=204)
@limiter.limit("10/minute")
async def hard_delete_vault_payment(
    request: Request,
    payment_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    _require_owner_or_admin(current_user)
    stmt = select(Payment).where(
        Payment.id == payment_id,
        Payment.tenant_id == current_user.tenant_id
    )
    result = await db.execute(stmt)
    payment = result.scalars().first()
    
    if not payment:
        raise NotFoundError(
            title="Payment Not Found",
            message="Payment not found in vault.",
        )
    if payment.status not in (PaymentStatus.void, PaymentStatus.failed):
        raise BadRequestError(
            title="Payment Can't Be Deleted",
            message="This payment is the record that money arrived, so it can't be deleted. Void it first if it was a mistake.",
        )

    # Capture details before permanent deletion
    payment_reference = payment.reference
    payment_amount = str(payment.amount)
        
    # Hard delete: Permanent destruction from the database
    await db.delete(payment)
    await db.commit()

    # ✅ Invalidate payment cache
    await invalidate_payment_cache(current_user.tenant_id)
    
    # ✅ Log the hard delete action for audit purposes
    await ActivityLogService.log(
        db=db, tenant_id=current_user.tenant_id, user_id=current_user.id,
        action="hard_delete_payment", target_type="payment", target_id=payment_id,
        details={"reference": payment_reference, "amount": payment_amount}
    )
    await db.commit()  # Commit the activity log flush
