"""Standalone quotations and token-scoped public quotation access."""
import logging
import secrets
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from fastapi import APIRouter, Depends, Request
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload
from app.core.config import get_settings
from app.core.errors import BadRequestError, GoneError, NotFoundError, ValidationFailedError, navigate_action
from app.core.phone import phone_variants
from app.core.limiter import limiter
from app.db.database import get_db, set_public_rls_context, set_rls_context
from app.dependencies.subscription import require_active_subscription
from app.models.quotations import Quotation, QuotationStatus
from app.models.clients import Client
from app.models.contracts import Contract
from app.models.invoices import Invoice
from app.models.client_invite import ClientInvite, ClientInviteStatus
from app.models.tenant_profile import TenantProfile
from app.models.tenants import Tenant
from app.models.users import User
from app.schemas.quotation import QuotationBooked, QuotationCreate, QuotationOut, PublicQuotationOut
from app.services import booking_factory
from app.services.cache import invalidate_client_cache
from app.services.invited_clients import invited_row_for_quotation
from app.services.number_generator import generate_document_number
from app.models.vehicles import Vehicle

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/quotations", tags=["quotations"])
settings = get_settings()
_PUBLIC_HOME = navigate_action("Go Home", "/")


async def _public_quotation(db: AsyncSession, token: str) -> Quotation:
    await set_public_rls_context(db, token)
    quotation = (await db.execute(
        select(Quotation).where(Quotation.share_token == token)
    )).scalars().first()
    if not quotation:
        raise NotFoundError(title="Link Not Recognized", message="We couldn't find this quotation. Check that the link is complete and try again.", action=_PUBLIC_HOME)
    if quotation.share_token_expires_at < datetime.now(timezone.utc):
        raise GoneError(title="Link Expired", message="This quotation link has expired. Contact the agency for a new link.", action=_PUBLIC_HOME)
    await set_rls_context(db, tenant_id=quotation.tenant_id)
    return quotation


@router.get("/", response_model=list[QuotationOut])
@limiter.limit("30/minute")
async def list_quotations(request: Request, db: AsyncSession = Depends(get_db), current_user: User = Depends(require_active_subscription)):
    from app.services.quotations import expire_quotations
    if await expire_quotations(db, datetime.now(timezone.utc), tenant_id=current_user.tenant_id):
        await db.commit()
    return (await db.execute(select(Quotation).where(Quotation.tenant_id == current_user.tenant_id).order_by(Quotation.created_at.desc()).limit(200))).scalars().all()


@router.delete("/{quotation_id}", status_code=204)
@limiter.limit("30/minute")
async def delete_quotation_route(request: Request, quotation_id: int, db: AsyncSession = Depends(get_db), current_user: User = Depends(require_active_subscription)):
    """Delete a quote that never became a booking (Invoices page, Quotations panel)."""
    from app.services.quotations import delete_quotation
    quotation = (await db.execute(select(Quotation).where(
        Quotation.id == quotation_id,
        Quotation.tenant_id == current_user.tenant_id,
    ))).scalars().first()
    if quotation is None:
        raise NotFoundError(title="Quotation Not Found", message="This quotation was already deleted. Refresh the page.")
    await delete_quotation(db, quotation)
    await db.commit()
    await invalidate_client_cache(current_user.tenant_id)


@router.post("/", response_model=QuotationOut, status_code=201)
@limiter.limit("20/minute")
async def create_quotation(request: Request, payload: QuotationCreate, db: AsyncSession = Depends(get_db), current_user: User = Depends(require_active_subscription)):
    if payload.scheduled_return_at <= payload.pickup_at:
        raise ValidationFailedError(title="Invalid Schedule", message="Return time must be after pickup time.")
    try:
        price = await booking_factory.quote_new(
            db, tenant_id=current_user.tenant_id, vehicle_id=payload.vehicle_id,
            pickup_raw=payload.pickup_at, return_raw=payload.scheduled_return_at,
            service_type=payload.service_type, service_details=payload.service_details,
            toll_fees=payload.toll_fees, parking_fees=payload.parking_fees,
            delivery_fee=payload.delivery_fee,
        )
    except Exception:
        raise
    total = Decimal(str(price["total"]))
    if payload.discount_amount > total:
        raise ValidationFailedError(title="Invalid Discount", message="Discount cannot exceed the quotation total.")
    vehicle = (await db.execute(select(Vehicle).where(Vehicle.id == payload.vehicle_id, Vehicle.tenant_id == current_user.tenant_id))).scalars().first()
    contact_conditions = [Client.phone.in_(phone_variants(payload.client_phone) or [payload.client_phone])]
    if payload.client_email:
        contact_conditions.append(func.lower(Client.email) == payload.client_email.strip().lower())
    matched_clients = (await db.execute(select(Client).where(
        Client.tenant_id == current_user.tenant_id,
        Client.is_archived.is_(False),
        or_(*contact_conditions),
    ))).scalars().all()
    if len({client.id for client in matched_clients}) > 1:
        raise BadRequestError(title="Client Details Match Multiple Records", message="The phone and email match different client records. Check the details before creating this quotation.")
    matched_client = matched_clients[0] if matched_clients else None
    number = await generate_document_number(db, Quotation, current_user.tenant_id, "Q", "quotation_number")
    quotation = Quotation(
        tenant_id=current_user.tenant_id, client_id=matched_client.id if matched_client else None, vehicle_id=vehicle.id, quotation_number=number,
        status=QuotationStatus.sent, client_name=payload.client_name,
        client_email=payload.client_email, client_phone=payload.client_phone,
        service_type=payload.service_type, pickup_at=payload.pickup_at,
        scheduled_return_at=payload.scheduled_return_at,
        pickup_location=payload.pickup_location, return_location=payload.return_location,
        destination=payload.destination, service_details=payload.service_details,
        toll_fees=payload.toll_fees, parking_fees=payload.parking_fees,
        delivery_fee=payload.delivery_fee, daily_rate=Decimal(str(price["daily_rate"] or 0)),
        amount_due=total - payload.discount_amount, discount_amount=payload.discount_amount,
        currency_code=price.get("currency_code", "KES"), notes=payload.notes,
        share_token=secrets.token_urlsafe(32),
        share_token_expires_at=datetime.now(timezone.utc) + timedelta(days=30),
    )
    db.add(quotation)
    await db.commit()
    await db.refresh(quotation)
    return quotation


@router.get("/public/{token}", response_model=PublicQuotationOut)
@limiter.limit("30/minute")
async def view_public_quotation(request: Request, token: str, db: AsyncSession = Depends(get_db)):
    quotation = await _public_quotation(db, token)
    stmt = select(Quotation).options(selectinload(Quotation.tenant).selectinload(Tenant.profile), selectinload(Quotation.vehicle), selectinload(Quotation.client)).where(Quotation.id == quotation.id)
    quotation = (await db.execute(stmt)).scalars().unique().first()
    profile = quotation.tenant.profile if quotation.tenant else None
    invoice = None
    contract = None
    if quotation.booking_id:
        invoice = (await db.execute(select(Invoice).where(
            Invoice.booking_id == quotation.booking_id,
            Invoice.tenant_id == quotation.tenant_id,
            Invoice.doc_type == "invoice",
            Invoice.invoice_kind.notin_(("deposit", "extras")),
        ).order_by(Invoice.created_at.desc()))).scalars().first()
        contract = (await db.execute(select(Contract).where(
            Contract.booking_id == quotation.booking_id,
            Contract.tenant_id == quotation.tenant_id,
        ))).scalars().first()
    return PublicQuotationOut(
        quotation_number=quotation.quotation_number, status=quotation.status,
        client_name=quotation.client_name, tenant_name=quotation.tenant.name if quotation.tenant else "Rental Agency",
        tenant_logo_url=profile.logo_url if profile else None, tenant_phone=profile.phone if profile else None,
        tenant_email=profile.email if profile else None,
        # No particular car is promised: make and model only, shown "or similar".
        vehicle_name=f"{quotation.vehicle.make} {quotation.vehicle.model}",
        pickup_at=quotation.pickup_at, scheduled_return_at=quotation.scheduled_return_at,
        pickup_location=quotation.pickup_location, return_location=quotation.return_location,
        destination=quotation.destination, amount_due=quotation.amount_due,
        discount_amount=quotation.discount_amount, daily_rate=quotation.daily_rate,
        currency_code=quotation.currency_code, notes=quotation.notes,
        accepted_at=quotation.accepted_at, share_token_expires_at=quotation.share_token_expires_at,
        client_id=quotation.client_id, booking_id=quotation.booking_id,
        client_status=quotation.client.status.value if quotation.client and hasattr(quotation.client.status, "value") else (quotation.client.status if quotation.client else None),
        client_verification_status=quotation.client.verification_status if quotation.client else None,
        client_verification_token=quotation.client.verification_token if quotation.client and quotation.client.verification_status in ("sent", "under_review") else None,
        invoice_token=invoice.share_token if invoice else None,
        invoice_status=invoice.status.value if invoice else None,
        invoice_amount_due=invoice.amount_due if invoice else None,
        invoice_amount_paid=invoice.amount_paid if invoice else None,
        contract_token=contract.share_token if contract else None,
        contract_status=contract.status.value if contract else None,
        contract_signed=bool(contract.signed_by_client) if contract else False,
        handover_signed=bool(contract.handover_signed_at) if contract else False,
    )


@router.post("/public/{token}/accept", response_model=PublicQuotationOut)
@limiter.limit("10/minute")
async def accept_public_quotation(request: Request, token: str, db: AsyncSession = Depends(get_db)):
    quotation = await _public_quotation(db, token)
    quotation = (await db.execute(select(Quotation).where(Quotation.id == quotation.id).with_for_update())).scalars().first()
    if quotation.status == QuotationStatus.accepted:
        raise BadRequestError(title="Already Accepted", message="This quotation has already been accepted.")
    if quotation.status != QuotationStatus.sent:
        raise BadRequestError(title="Unavailable Quotation", message="This quotation can no longer be accepted. Contact the agency for help.")
    accepted_at = datetime.now(timezone.utc)
    quotation.status = QuotationStatus.accepted
    quotation.accepted_at = accepted_at
    # Accepting books nothing (user decision 2027-01-01): the agency is told and
    # books it the usual way. The link, for the client to send their details,
    # now lasts until the pickup time; an unbooked quote then expires.
    quotation.share_token_expires_at = max(quotation.pickup_at, accepted_at + timedelta(days=1))
    if quotation.client_id is None:
        invite = (await db.execute(select(ClientInvite).where(ClientInvite.token == token))).scalars().first()
        if invite is None:
            # Not on file yet: they show on the Clients list as Invited until
            # they fill in their details through this quotation's link.
            invited = await invited_row_for_quotation(
                db, quotation.tenant_id, quotation.client_name, quotation.client_phone,
                quotation.share_token_expires_at,
            )
            invite = ClientInvite(
                tenant_id=quotation.tenant_id,
                token=token,
                status=ClientInviteStatus.pending,
                expires_at=quotation.share_token_expires_at,
                expected_name=quotation.client_name,
                expected_phone=quotation.client_phone,
                client_id=invited.id if invited else None,
            )
            db.add(invite)
    tenant_id, quotation_id = quotation.tenant_id, quotation.id
    number, client_name = quotation.quotation_number, quotation.client_name
    await db.commit()
    await invalidate_client_cache(tenant_id)
    await _notify_accepted(db, tenant_id, quotation_id, number, client_name)
    return await view_public_quotation(request, token, db)


async def _notify_accepted(db: AsyncSession, tenant_id: int, quotation_id: int, number: str, client_name: str) -> None:
    """Tell the agency owner (best effort: the acceptance is already saved)."""
    from app.services.notification_triggers import NotificationTriggers
    try:
        tenant = (await db.execute(select(Tenant).where(Tenant.id == tenant_id))).scalars().first()
        if tenant and tenant.owner_id:
            await NotificationTriggers.on_quotation_accepted(
                db=db, tenant_id=tenant_id, target_user_id=tenant.owner_id,
                quotation_id=quotation_id, quotation_number=number, client_name=client_name,
            )
            await db.commit()
    except Exception:
        await db.rollback()
        logger.exception("Quotation %s accepted; the agency notification failed", number)
    await set_rls_context(db, tenant_id=tenant_id)


@router.post("/{quotation_id}/booked", response_model=QuotationOut)
@limiter.limit("30/minute")
async def mark_booked_route(request: Request, quotation_id: int, payload: QuotationBooked, db: AsyncSession = Depends(get_db), current_user: User = Depends(require_active_subscription)):
    """Staff booked an accepted quote the usual way: link it (it leaves the Quotations panel)
    and charge the quoted total."""
    from app.services.quotations import mark_quotation_booked
    quotation = (await db.execute(select(Quotation).where(
        Quotation.id == quotation_id,
        Quotation.tenant_id == current_user.tenant_id,
    ).with_for_update())).scalars().first()
    if quotation is None:
        raise NotFoundError(title="Quotation Not Found", message="This quotation was deleted. Refresh the page.")
    await mark_quotation_booked(db, quotation, payload.booking_id)
    await db.commit()
    from app.services.cache import invalidate_booking_cache, invalidate_invoice_cache
    await invalidate_invoice_cache(current_user.tenant_id)
    await invalidate_booking_cache(current_user.tenant_id)
    await db.refresh(quotation)
    return quotation
