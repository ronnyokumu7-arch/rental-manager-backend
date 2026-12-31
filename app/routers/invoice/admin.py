# app/routers/invoice/admin.py  (invoice management router)
"""
✅ INVOICE MANAGEMENT — list / get / create / update / void / pdf / share-link.

✅ ERROR SYSTEM: typed AppException subclasses (app.core.errors).
✅ AUDIT (Phase B):
  - PDF generation failures → typed ServerError (was raw 500).
  - share-link response carries a success envelope.
"""
from decimal import Decimal
from typing import Optional

from fastapi import APIRouter, Depends, Query, Request, Response, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.brand import app_url
from app.schemas.standard_response import success_with_data
from app.core.config import get_settings
from app.core.errors import (
    AppException,
    BadRequestError,
    NotFoundError,
    ServerError,
)
from app.core.limiter import limiter
from app.db.database import get_db
from app.dependencies.auth import get_current_user
from app.dependencies.subscription import require_active_subscription
from app.models.bookings import Booking
from app.models.invoices import Invoice, InvoiceStatus
from app.models.users import User
from app.schemas.invoice import InvoiceCreate, InvoiceOut, InvoiceUpdate
from app.schemas.pagination import PaginatedResponse, paginate_items
from app.services.cache import (
    get_cached_invoice_list, set_cached_invoice_list,
    invalidate_invoice_cache, invalidate_subscription_cache,
    invalidate_booking_cache, invalidate_contract_cache,
)
from app.services import contract_versions
from app.services.invoice_pdf import generate_invoice_pdf, invoice_file_name, keep_share_link
from app.services.invoices import calculate_invoice_discount, create_invoice_for_booking, restatus_after_price_change
from app.services.invoice_sync import sync_invoice_to_booking

# ✅ NEW: Import Activity Loggers
from app.services.activity_logs.invoice import InvoiceActivityLogger
from app.services.activity_logs.payment import PaymentActivityLogger

router = APIRouter()
settings = get_settings()


# ✅ Helper to safely convert Invoice → InvoiceOut with denormalized UI fields
def serialize_invoice(invoice: Invoice) -> InvoiceOut:
    """Manually populate denormalized UI fields to prevent MissingGreenlet errors."""
    booking = invoice.booking
    client = getattr(booking, "client", None) if booking else None
    
    return InvoiceOut(
        id=invoice.id,
        tenant_id=invoice.tenant_id,
        booking_id=invoice.booking_id,
        invoice_number=invoice.invoice_number,
        status=invoice.status,
        doc_type=invoice.doc_type,
        invoice_kind=invoice.invoice_kind,
        share_token=invoice.share_token,
        share_token_expires_at=invoice.share_token_expires_at,
        amount_due=invoice.amount_due,
        amount_paid=invoice.amount_paid,
        discount_amount=invoice.discount_amount,
        discount_percent=invoice.discount_percent,
        discount_reason=invoice.discount_reason,
        currency_code=invoice.currency_code,
        due_date=invoice.due_date,
        paid_at=invoice.paid_at,
        pdf_path=invoice.pdf_path,
        notes=invoice.notes,
        created_at=invoice.created_at,
        updated_at=invoice.updated_at,
        
        # ✅ Manually set denormalized fields
        booking_number=getattr(booking, "booking_number", None) if booking else None,
        client_id=client.id if client else None,
        client_name=getattr(client, "full_name", None) if client else None,
        client_phone=getattr(client, "phone", None) if client else None,
        vehicle_plate=getattr(booking.vehicle, "plate_number", None) if booking and booking.vehicle else None,
        vehicle_name=f"{booking.vehicle.make} {booking.vehicle.model}" if booking and booking.vehicle else None,
    )


async def _load_invoice_or_404(
    db: AsyncSession, invoice_id: int, tenant_id: int, eager: bool = False,
) -> Invoice:
    """✅ DRY tenant-scoped loader; eager=True adds booking→client/vehicle."""
    stmt = select(Invoice)
    if eager:
        stmt = stmt.options(
            selectinload(Invoice.booking).selectinload(Booking.client),
            selectinload(Invoice.booking).selectinload(Booking.vehicle),
        )
    stmt = stmt.where(Invoice.id == invoice_id, Invoice.tenant_id == tenant_id)
    invoice = (await db.execute(stmt)).scalars().unique().first()
    if not invoice:
        raise NotFoundError(
            title="Invoice Not Found",
            message="We couldn't find this invoice, or you may not have access to it.",
        )
    return invoice


@router.get("/", response_model=PaginatedResponse[InvoiceOut])
@limiter.limit("60/minute")
async def list_invoices(
    request: Request,
    status_filter: Optional[InvoiceStatus] = Query(None, alias="status"),
    booking_id: Optional[int] = Query(None),
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_active_subscription),
):
    # ✅ Tenant-scoped caching
    cached = await get_cached_invoice_list(current_user.tenant_id, status_filter, booking_id)
    if cached is not None:
        return paginate_items(cached, total=len(cached), page=page, page_size=page_size)

    # ✅ FIXED: Added selectinload for Invoice.booking.vehicle
    stmt = select(Invoice).options(
        selectinload(Invoice.booking).selectinload(Booking.client),
        selectinload(Invoice.booking).selectinload(Booking.vehicle),
    ).where(Invoice.tenant_id == current_user.tenant_id)
    
    if status_filter:
        stmt = stmt.where(Invoice.status == status_filter)
    if booking_id is not None:
        stmt = stmt.where(Invoice.booking_id == booking_id)
        
    stmt = stmt.order_by(Invoice.created_at.desc())
    result = await db.execute(stmt)
    invoices = result.scalars().unique().all()

    # ✅ NEW: Serialize with denormalized UI fields before caching
    serialized_invoices = [serialize_invoice(inv) for inv in invoices]
    
    await set_cached_invoice_list(current_user.tenant_id, status_filter, booking_id, serialized_invoices)
    return paginate_items(serialized_invoices, total=len(serialized_invoices), page=page, page_size=page_size)


@router.get("/{invoice_id}", response_model=InvoiceOut)
@limiter.limit("60/minute")
async def get_invoice(
    request: Request,
    invoice_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_active_subscription),
):
    invoice = await _load_invoice_or_404(db, invoice_id, current_user.tenant_id, eager=True)
    return serialize_invoice(invoice)


@router.post("/", response_model=InvoiceOut, status_code=status.HTTP_201_CREATED)
@limiter.limit("20/minute")
async def create_invoice(
    request: Request,
    payload: InvoiceCreate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_active_subscription),
):
    booking_stmt = select(Booking).where(
        Booking.id == payload.booking_id,
        Booking.tenant_id == current_user.tenant_id
    )
    booking_result = await db.execute(booking_stmt)
    booking = booking_result.scalars().first()
    
    if not booking:
        raise NotFoundError(
            title="Booking Not Found",
            message="We couldn't find this booking, or you may not have access to it.",
        )

    invoice = await create_invoice_for_booking(
        booking,
        db,
        custom_amount=payload.amount_due,
        custom_currency=payload.currency_code,
        discount_amount=payload.discount_amount,
        discount_percent=payload.discount_percent,
        discount_reason=payload.discount_reason,
        due_date_override=payload.due_date,
        notes=payload.notes,
        user_id=current_user.id,
    )
    
    # ✅ FIXED: Re-fetch with eager loading for Invoice.booking.vehicle
    invoice = await _load_invoice_or_404(db, invoice.id, current_user.tenant_id, eager=True)

    # ✅ Invalidate cache
    await invalidate_invoice_cache(current_user.tenant_id)
    
    # ✅ NEW: Log the invoice creation
    try:
        await InvoiceActivityLogger.on_created(
            db=db,
            tenant_id=current_user.tenant_id,
            user_id=current_user.id,
            invoice=invoice,
        )
    except Exception as e:
        print(f"⚠️ Warning: Failed to log invoice creation: {e}")
    
    # ✅ NEW: Return serialized with denormalized UI fields
    return serialize_invoice(invoice)


@router.patch("/{invoice_id}", response_model=InvoiceOut)
@limiter.limit("20/minute")
async def update_invoice(
    request: Request,
    invoice_id: int,
    updates: InvoiceUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_active_subscription),
):
    invoice = await _load_invoice_or_404(db, invoice_id, current_user.tenant_id)

    has_price_update = bool(
        {"amount_due", "discount_amount", "discount_percent"} & updates.model_fields_set
    )
    if invoice.status in (InvoiceStatus.paid, InvoiceStatus.void) and has_price_update:
        raise BadRequestError(
            title="Invoice Locked",
            message=f"Cannot modify the pricing of a {invoice.status.value} invoice.",
        )

    # The booking's price before this edit, for the contract (see below).
    booking = None
    if has_price_update and invoice.booking_id:
        booking = (await db.execute(select(Booking).where(Booking.id == invoice.booking_id))).scalars().first()
    price_before = await contract_versions.price_before(db, booking) if booking else None

    update_data = updates.model_dump(exclude_unset=True)
    amount_due_was_supplied = "amount_due" in update_data
    discount_percent_was_supplied = "discount_percent" in update_data

    if discount_percent_was_supplied:
        discount_percent = update_data.pop("discount_percent") or Decimal("0")
        gross_total = update_data.pop("amount_due", None)
        update_data.pop("discount_amount", None)

        if gross_total is None and invoice.booking_id:
            gross_total = (
                await db.execute(
                    select(Booking.total_amount).where(Booking.id == invoice.booking_id)
                )
            ).scalar_one_or_none()

        if gross_total is None:
            gross_total = (
                invoice.amount_due + invoice.discount_amount
                if invoice.discount_percent > 0
                else invoice.amount_due
            )

        amount_due, discount_amount = calculate_invoice_discount(
            Decimal(gross_total), discount_percent
        )
        if amount_due < Decimal(invoice.amount_paid or 0):
            raise BadRequestError(
                title="Discount Exceeds Balance",
                message="The discount cannot reduce the invoice below the amount already paid.",
            )

        invoice.amount_due = amount_due
        invoice.discount_amount = discount_amount
        invoice.discount_percent = discount_percent

    for field, value in update_data.items():
        setattr(invoice, field, value)
    if has_price_update:
        restatus_after_price_change(invoice)

    # Keep booking totals gross when an explicit invoice total is supplied.
    booking_synced = False
    if amount_due_was_supplied:
        booking_synced = (await sync_invoice_to_booking(db, invoice)) is not None

    # A signed contract keeps the price it was signed with; the new price goes in a new version.
    if booking:
        await contract_versions.retire_if_price_changed(db, booking, price_before, user_id=current_user.id)

    await db.commit()
    
    # ✅ FIXED: Re-fetch with eager loading for Invoice.booking.vehicle
    invoice = await _load_invoice_or_404(db, invoice.id, current_user.tenant_id, eager=True)
    
    # ✅ Invalidate caches
    await invalidate_invoice_cache(current_user.tenant_id)
    if has_price_update:
        await invalidate_contract_cache(current_user.tenant_id)
    if booking_synced:
        await invalidate_booking_cache(current_user.tenant_id)
    
    # ✅ NEW: Return serialized with denormalized UI fields
    return serialize_invoice(invoice)


@router.post("/{invoice_id}/void", response_model=InvoiceOut)
@limiter.limit("10/minute")
async def void_invoice(
    request: Request,
    invoice_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_active_subscription),
):
    invoice = await _load_invoice_or_404(db, invoice_id, current_user.tenant_id)

    if invoice.status == InvoiceStatus.void:
        raise BadRequestError(
            title="Already Void",
            message="This invoice is already void.",
        )
    if invoice.status == InvoiceStatus.paid:
        raise BadRequestError(
            title="Paid Invoices Can't Be Voided",
            message="This invoice has payments recorded. Void is unavailable once paid.",
        )

    invoice.status = InvoiceStatus.void
    await db.commit()
    
    # ✅ FIXED: Re-fetch with eager loading for Invoice.booking.vehicle
    invoice = await _load_invoice_or_404(db, invoice.id, current_user.tenant_id, eager=True)
    
    # ✅ Invalidate both invoice and subscription caches
    await invalidate_invoice_cache(current_user.tenant_id)
    await invalidate_subscription_cache(current_user.tenant_id)
    
    # ✅ NEW: Log the invoice void
    try:
        await InvoiceActivityLogger.on_voided(
            db=db,
            tenant_id=current_user.tenant_id,
            user_id=current_user.id,
            invoice=invoice,
        )
    except Exception as e:
        print(f"⚠️ Warning: Failed to log invoice void: {e}")
    
    # ✅ NEW: Return serialized with denormalized UI fields
    return serialize_invoice(invoice)


@router.get("/{invoice_id}/pdf")
@limiter.limit("30/minute")
async def download_invoice_pdf(
    request: Request,
    invoice_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_active_subscription),
):
    invoice = await _load_invoice_or_404(db, invoice_id, current_user.tenant_id, eager=True)

    # ✅ Phase B: PDF engine failures → typed, retryable error (was raw 500)
    try:
        pdf_bytes = await generate_invoice_pdf(invoice, db)
    except (AppException,):
        raise
    except Exception as e:
        print(f"⚠️ PDF generation failed for invoice {invoice.id}: {e}")
        raise ServerError(
            title="PDF Generation Failed",
            message="We couldn't generate the PDF just now. Please try again in a moment.",
        )
    
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": f"attachment; filename={invoice_file_name(invoice)}"},
    )


@router.get("/{invoice_id}/receipts", response_model=dict)
@limiter.limit("60/minute")
async def list_invoice_receipts(
    request: Request,
    invoice_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_active_subscription),
):
    """Every receipt of this invoice kept as an original (the first print of each),
    with its status now: valid, replaced or cancelled. See receipt_originals."""
    from app.services import receipt_originals

    invoice = await _load_invoice_or_404(db, invoice_id, current_user.tenant_id)
    rows = await receipt_originals.receipts(db, invoice)
    return success_with_data(
        title="Receipts",
        message="Every receipt kept for this invoice.",
        data={
            "receipts": [
                {
                    "id": r["original"].id,
                    "receipt_no": r["original"].receipt_no,
                    "kind": r["original"].kind,
                    "payment_id": r["original"].payment_id,
                    "amount": format(r["original"].amount, "f"),
                    "currency": r["original"].currency_code,
                    "issued_at": r["original"].issued_at.isoformat() if r["original"].issued_at else None,
                    "status": r["status"],
                }
                for r in rows
            ]
        },
    )


@router.get("/{invoice_id}/receipts/{receipt_id}/original")
@limiter.limit("20/minute")
async def download_receipt_original(
    request: Request,
    invoice_id: int,
    receipt_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_active_subscription),
):
    """The receipt exactly as first printed and kept. Not a new drawing."""
    from app.models.receipt_originals import ReceiptOriginal
    from app.services import receipt_originals

    invoice = await _load_invoice_or_404(db, invoice_id, current_user.tenant_id)
    original = (
        await db.execute(
            select(ReceiptOriginal).where(
                ReceiptOriginal.id == receipt_id,
                ReceiptOriginal.invoice_id == invoice.id,
                ReceiptOriginal.tenant_id == invoice.tenant_id,
            )
        )
    ).scalars().first()
    if original is None:
        raise NotFoundError(title="Receipt Not Found", message="We couldn't find that receipt for this invoice.")
    pdf = await receipt_originals.fetch(original)
    if pdf is None:
        raise ServerError(
            title="Original Not Available",
            message="We couldn't open the original just now. Please try again in a moment.",
        )
    return Response(
        content=pdf,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="receipt-{original.receipt_no}-original.pdf"'},
    )


@router.post("/{invoice_id}/share-link", response_model=dict)
@limiter.limit("20/minute")
async def generate_invoice_share_link(
    request: Request,
    invoice_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_active_subscription),
):
    invoice = await _load_invoice_or_404(db, invoice_id, current_user.tenant_id)

    # The same link every time (printed QR codes and sent links keep working), good for 30 more days.
    keep_share_link(invoice)

    # ✅ FIXED: Flip status from draft to sent (mirrors contracts behavior)
    if invoice.status == InvoiceStatus.draft:
        invoice.status = InvoiceStatus.sent

    await db.commit()
    await db.refresh(invoice)
    
    # ✅ Invalidate cache
    await invalidate_invoice_cache(current_user.tenant_id)

    # The app address in use (Rental Garage, or the agency's own address): app/core/brand.py
    base_url = app_url()
    return success_with_data(
        title="Share Link Ready",
        message="The payment link is valid for 30 days.",
        data={
            "share_token": invoice.share_token,
            "share_url": f"{base_url}/invoice/{invoice.share_token}",
            "expires_at": invoice.share_token_expires_at.isoformat(),
        },
    )
