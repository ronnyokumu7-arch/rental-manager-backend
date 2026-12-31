"""Convert accepted, verified quotations into their operational documents."""
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import timeutils
from app.core.errors import BadRequestError
from app.db.database import set_rls_context
from app.models.bookings import Booking, BookingStatus
from app.models.clients import Client, ClientStatus, ClientVerificationStatus
from app.models.contracts import Contract, ContractStatus
from app.models.invoices import Invoice, InvoiceStatus
from app.models.quotations import Quotation, QuotationStatus
from app.services import booking_factory
from app.services.cache import invalidate_booking_cache, invalidate_contract_cache, invalidate_invoice_cache
from app.services.contracts import ensure_contract_for_booking
from app.services.invoices import calculate_invoice_adjustment
from app.services.number_generator import generate_booking_number, generate_contract_number, generate_invoice_number


async def materialize_verified_quotation(
    db: AsyncSession, quotation_id: int, tenant_id: int, user_id: int | None = None,
) -> Booking | None:
    """Idempotently create booking, invoice and contract after client verification.

    All three records and the quotation link commit together. Accepted pricing
    is taken from the quotation snapshot; only vehicle availability is checked
    again before converting it into a confirmed booking.
    """
    await set_rls_context(db, tenant_id=tenant_id, user_id=user_id)
    quotation = (await db.execute(
        select(Quotation).where(
            Quotation.id == quotation_id,
            Quotation.tenant_id == tenant_id,
        ).with_for_update()
    )).scalars().first()
    if not quotation or quotation.status != QuotationStatus.accepted or not quotation.client_id:
        return None

    client = (await db.execute(select(Client).where(
        Client.id == quotation.client_id,
        Client.tenant_id == quotation.tenant_id,
    ))).scalars().first()
    if (
        not client or client.status != ClientStatus.active
        or client.verification_status != ClientVerificationStatus.verified.value
        or client.is_archived
    ):
        return None

    booking = None
    if quotation.booking_id:
        booking = (await db.execute(select(Booking).where(
            Booking.id == quotation.booking_id,
            Booking.tenant_id == quotation.tenant_id,
        ))).scalars().first()
        if not booking:
            quotation.booking_id = None

    if booking is None:
        pickup, ret = quotation.pickup_at, quotation.scheduled_return_at
        try:
            timeutils.validate_new_schedule(pickup, ret)
        except ValueError as exc:
            raise BadRequestError(title="Quotation Schedule Unavailable", message=str(exc))
        vehicle = await booking_factory._load_vehicle(db, quotation.tenant_id, quotation.vehicle_id)
        await booking_factory._assert_vehicle_free(
            db, tenant_id=quotation.tenant_id, vehicle_id=vehicle.id,
            pickup=pickup, ret=ret, plate=vehicle.plate_number,
        )
        booking = Booking(
            tenant_id=quotation.tenant_id,
            client_id=client.id,
            vehicle_id=vehicle.id,
            booking_number=await generate_booking_number(db, quotation.tenant_id),
            destination=quotation.destination,
            pickup_location=quotation.pickup_location,
            return_location=quotation.return_location,
            start_date=pickup,
            end_date=ret,
            pickup_at=pickup,
            scheduled_return_at=ret,
            service_type=quotation.service_type,
            service_details=quotation.service_details,
            daily_rate=quotation.daily_rate,
            # The price before the quotation's discount: the invoice below carries the discount.
            computed_total=quotation.amount_due + Decimal(quotation.discount_amount or 0),
            total_amount=quotation.amount_due + Decimal(quotation.discount_amount or 0),
            manually_adjusted=bool(quotation.discount_amount),
            price_note=f"Accepted quotation {quotation.quotation_number}",
            toll_fees=quotation.toll_fees,
            parking_fees=quotation.parking_fees,
            delivery_fee=quotation.delivery_fee,
            currency_code=quotation.currency_code,
            status=BookingStatus.confirmed,
            created_by=user_id,
            deposit_amount=vehicle.deposit_amount or 0,
        )
        db.add(booking)
        await db.flush()
        quotation.booking_id = booking.id

    invoice = (await db.execute(select(Invoice).where(
        Invoice.booking_id == booking.id,
        Invoice.tenant_id == quotation.tenant_id,
        Invoice.doc_type == "invoice",
        Invoice.invoice_kind.notin_(("deposit", "extras")),
    ))).scalars().first()
    if not invoice:
        _due, discount, percent = calculate_invoice_adjustment(
            quotation.amount_due + Decimal(quotation.discount_amount or 0), quotation.amount_due
        )
        invoice = Invoice(
            tenant_id=quotation.tenant_id,
            booking_id=booking.id,
            invoice_number=await generate_invoice_number(db, quotation.tenant_id),
            status=InvoiceStatus.sent,
            doc_type="invoice",
            amount_due=quotation.amount_due,
            amount_paid=0,
            discount_amount=discount,
            discount_percent=percent,
            currency_code=quotation.currency_code,
            due_date=quotation.pickup_at,
            notes=quotation.notes,
            share_token=str(uuid.uuid4()),
            share_token_expires_at=datetime.now(timezone.utc) + timedelta(days=30),
            created_by=user_id,
        )
        db.add(invoice)
        await db.flush()
    from app.services.deposits import sync_deposit
    await sync_deposit(db, booking)

    contract = await ensure_contract_for_booking(booking, db)
    if not contract.share_token:
        contract.share_token = str(uuid.uuid4())
        contract.share_token_expires_at = datetime.now(timezone.utc) + timedelta(days=30)
    if contract.status == ContractStatus.draft:
        contract.status = ContractStatus.sent
    contract.created_by = contract.created_by or user_id

    await db.commit()
    await invalidate_booking_cache(quotation.tenant_id)
    await invalidate_invoice_cache(quotation.tenant_id)
    await invalidate_contract_cache(quotation.tenant_id)
    return booking
