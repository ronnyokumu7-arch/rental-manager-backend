"""
✅ PUBLIC CONTRACT PAGE — view / pdf / sign (client-facing).

✅ ERROR SYSTEM: typed AppException subclasses (app.core.errors).
✅ COPY RULE: client-facing — messages point clients at the agency.
✅ AUDIT (Phase B):
  - Signature base64 validated + size-capped (was: raw 500 / memory abuse).
  - Signature upload failures → typed ServerError.
  - Auto-start swallow now logs instead of silent pass.
  - Sign response carries a success envelope.
"""
import base64
import binascii
import io
import logging
import uuid
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, BackgroundTasks, Depends, Request, Response, UploadFile
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.schemas.standard_response import success_with_data
from app.core.errors import (
    AppException,
    BadRequestError,
    GoneError,
    NotFoundError,
    ServerError,
    ValidationFailedError,
    navigate_action,
)
from app.core.limiter import limiter
from app.db.database import get_db, set_public_rls_context, set_rls_context
from app.companies.payer import is_company_trip, payer
from app.models.bookings import Booking
from app.models.contracts import Contract, ContractStatus
from app.models.invoices import Invoice, InvoiceStatus
from app.models.tenant_profile import TenantProfile
from app.models.vehicles import Vehicle
from app.schemas.contract import ContractSignPayload, ContractHandoverPayload, PublicContractView
from app.services.notification_triggers import NotificationTriggers
from app.services.cache import (
    invalidate_booking_cache, invalidate_vehicle_cache, invalidate_contract_cache,
    invalidate_invoice_cache,
)
from app.services.contract_pdf import generate_contract_pdf
from app.services.activity_logs.contract import ContractActivityLogger
from app.services.storage import upload_file
# ✅ NEW: Import to fetch the merged policy document (defaults + tenant overrides)
from app.services import business_policy, contract_clauses, contract_originals, contract_price, contract_terms, document_templates

router = APIRouter()

# ✅ Logger for proper production error tracking (replaces bare print())
logger = logging.getLogger(__name__)

# ✅ Client-facing errors lead home, never to the dashboard
_PUBLIC_HOME = navigate_action("Go Home", "/")

# ✅ Signature safety: ~1MB decoded is generous for a signature PNG
MAX_SIGNATURE_BYTES = 1_000_000
INVOICE_SHARE_LINK_DAYS = 30
DEFAULT_HANDOVER_ITEMS = [
    "Spare tyre",
    "Jack and wheel spanner",
    "Warning triangle",
    "First-aid kit",
    "Radio / Bluetooth",
    "Catalytic converter",
]


def _ensure_public_invoice_payment_link(
    invoice: Invoice,
    now: datetime,
) -> tuple[str | None, bool]:
    """Return a current payment token for an invoice with an outstanding balance."""
    if (
        invoice.status in (InvoiceStatus.paid, InvoiceStatus.void)
        or invoice.amount_due <= (invoice.amount_paid or 0)
    ):
        return None, False

    token_is_current = bool(invoice.share_token) and (
        invoice.share_token_expires_at is None
        or invoice.share_token_expires_at >= now
    )
    changed = False
    if not token_is_current:
        invoice.share_token = str(uuid.uuid4())
        invoice.share_token_expires_at = now + timedelta(days=INVOICE_SHARE_LINK_DAYS)
        changed = True
    if invoice.status == InvoiceStatus.draft:
        invoice.status = InvoiceStatus.sent
        changed = True
    return invoice.share_token, changed


async def _load_contract_by_token(db, token: str) -> Contract:
    """✅ DRY public token guard: 404 unknown / 410 expired (was triplicated)."""
    await set_public_rls_context(db, token)
    contract = (await db.execute(
        select(Contract).where(Contract.share_token == token)
    )).scalars().first()
    if not contract:
        raise NotFoundError(
            title="Link No Longer Active",
            message="This contract link isn't active. The agency may have sent you a newer one, so open their latest message or ask them for the current link.",
            action=_PUBLIC_HOME,
        )
    if contract.share_token_expires_at and contract.share_token_expires_at < datetime.now(timezone.utc):
        raise GoneError(
            title="Link Expired",
            message="This contract link has expired. Ask the agency to send you a new one.",
            action=_PUBLIC_HOME,
        )
    await set_rls_context(db, tenant_id=contract.tenant_id)
    return contract


async def _load_booking_locked(db, booking_id: int) -> Booking:
    # ✅ FIX: Eagerly load tenant to prevent MissingGreenlet lazy-load errors
    stmt = (
        select(Booking)
        .options(selectinload(Booking.tenant)) 
        .where(Booking.id == booking_id)
        .with_for_update()
    )
    booking = (await db.execute(stmt)).scalars().first()
    if not booking:
        raise NotFoundError(
            title="Booking Not Found",
            message="We couldn't find this booking. Contact the agency for help.",
            action=_PUBLIC_HOME,
        )
    return booking


def _decode_signature(payload) -> bytes:
    """✅ Phase B: validate + cap client-supplied signature data (was raw 500)."""
    data_url = payload.signature
    if "," in data_url:
        header, _, b64 = data_url.partition(",")
        if not header.startswith("data:image/"):
            raise ValidationFailedError(
                title="Invalid Signature",
                message="The signature must be an image. Please sign again.",
                field_errors={"signature": "Must be an image (PNG/JPG)"},
            )
    else:
        b64 = data_url
    try:
        signature_bytes = base64.b64decode(b64, validate=True)
    except (binascii.Error, ValueError):
        raise ValidationFailedError(
            title="Invalid Signature",
            message="The signature image couldn't be read. Please sign again.",
            field_errors={"signature": "Couldn't be decoded — sign again"},
        )
    if not signature_bytes or len(signature_bytes) > MAX_SIGNATURE_BYTES:
        raise ValidationFailedError(
            title="Signature Too Large",
            message="The signature image is too large. Please sign again with a simpler stroke.",
            field_errors={"signature": "Keep it under 1 MB"},
        )
    return signature_bytes


@router.get("/public/{token}", response_model=PublicContractView)
@limiter.limit("30/minute")
async def view_contract_public(request: Request, token: str, db=Depends(get_db)):
    contract = await _load_contract_by_token(db, token)

    stmt = select(Contract).options(
        selectinload(Contract.booking).selectinload(Booking.client),
        selectinload(Contract.booking).selectinload(Booking.vehicle),
        selectinload(Contract.booking).selectinload(Booking.driver),
        selectinload(Contract.booking).selectinload(Booking.tenant)
    ).where(Contract.share_token == token)

    contract = (await db.execute(stmt)).scalars().unique().first()

    booking = contract.booking
    # A company pays: the driver who opens this gets no prices and no way to the company's invoice.
    paid_by = payer(booking, None).name if is_company_trip(booking) else None
    invoice = (await db.execute(
        select(Invoice)
        .where(
            Invoice.booking_id == booking.id,
            Invoice.tenant_id == contract.tenant_id,
            Invoice.doc_type == "invoice",
            Invoice.invoice_kind.notin_(("deposit", "extras")),
            Invoice.status != InvoiceStatus.void,
            Invoice.status != InvoiceStatus.paid,
            Invoice.amount_due > func.coalesce(Invoice.amount_paid, 0),
        )
        .order_by(Invoice.created_at.desc())
        .with_for_update()
    )).scalars().first() if booking and not paid_by else None
    invoice_token = None
    if invoice:
        invoice_token, invoice_changed = _ensure_public_invoice_payment_link(
            invoice,
            datetime.now(timezone.utc),
        )
        if invoice_changed:
            await db.commit()
            await invalidate_invoice_cache(contract.tenant_id)

    tenant_profile = None
    if booking.tenant_id:
        tenant_profile = (await db.execute(
            select(TenantProfile).where(TenantProfile.tenant_id == booking.tenant_id)
        )).scalars().first()

    # ✅ Fetch the merged policy document and FLATTEN {category: [clauses]}
    #    into a single list, tagging each clause with its category so the
    #    PublicContractView schema (List[Dict]) validates and the frontend
    #    PoliciesTab can group by `category`.
    effective_policies = None
    if booking.tenant_id:
        try:
            policy_doc = await contract_clauses.for_contract(db, contract)  # as signed, else live
            # Only the clauses for this booking's service, as on the PDF.
            policy_doc = business_policy.for_service(policy_doc, getattr(booking, "service_type", None))
            terms = contract_terms.terms_for(contract, booking, booking.vehicle)
            policy_doc = contract_terms.apply_terms(policy_doc, {**terms, "deposit": None} if paid_by else terms)
            flat = []
            for cat, clauses in (policy_doc or {}).items():
                for c in (clauses or []):
                    if isinstance(c, dict):
                        flat.append({**c, "category": cat})
            effective_policies = flat
        except Exception:
            logger.exception(f"Failed to load effective policies for public contract {contract.id}")

    # As signed, else the booking as it is now (the price is what is invoiced).
    shown = await contract_price.shown(db, contract, booking)
    price, facts = shown["price"], shown["booking"]
    client_facts, car, driver_facts = shown["client"] or {}, shown["vehicle"] or {}, shown["driver"] or {}

    return PublicContractView(
        contract_number=contract.contract_number,
        booking_id=booking.id,
        tenant_name=booking.tenant.name if booking.tenant else "Unknown",
        tenant_logo_url=tenant_profile.logo_url if tenant_profile else None,
        tenant_address=tenant_profile.address if tenant_profile else None,
        tenant_phone=tenant_profile.phone if tenant_profile else None,
        tenant_email=tenant_profile.email if tenant_profile else None,
        client_name=client_facts.get("full_name") or "Unknown",
        client_phone=client_facts.get("phone"),
        id_number=client_facts.get("id_number"),
        vehicle_make=car.get("make") or "Unknown",
        vehicle_model=car.get("model") or "Unknown",
        vehicle_plate=car.get("plate_number") or "Unknown",
        start_date=facts["start_date"],
        end_date=facts["end_date"],
        billable_days=facts.get("billable_days"),
        version=contract.version or 1,
        total_amount=None if paid_by else price["total"],
        price=None if paid_by else price,
        paid_by=paid_by,
        hirer=shown.get("company"),
        currency_code=price["currency"],
        invoice_token=invoice_token,
        invoice_status=invoice.status.value if invoice else None,
        invoice_amount_due=str(invoice.amount_due) if invoice else None,
        invoice_amount_paid=str(invoice.amount_paid or 0) if invoice else None,
        status=contract.status,
        signed_by_client=contract.signed_by_client,
        created_at=contract.created_at,
        driver_name=driver_facts.get("full_name"),
        driver_phone=driver_facts.get("phone"),
        driver_dl_number=driver_facts.get("dl_number"),
        # ✅ NEW: Pass dynamic terms and policies to the frontend
        # As signed, else today's (contract_clauses.notes_for).
        contract_terms=contract_clauses.notes_for(contract, tenant_profile)["terms"],
        contract_footer=contract_clauses.notes_for(contract, tenant_profile)["footer"],
        effective_policies=effective_policies,
        # ✅ NEW: Handover checklist data for the public signing page
        handover_items=contract.handover_items or DEFAULT_HANDOVER_ITEMS,
        handover_checklist=contract.handover_checklist,
        handover_signed_at=contract.handover_signed_at,
    )


@router.get("/public/{token}/pdf")
@limiter.limit("15/minute")
async def download_contract_pdf_public(request: Request, token: str, db=Depends(get_db)):
    contract = await _load_contract_by_token(db, token)

    # ✅ Phase B: PDF engine failures → typed, retryable error (was raw 500)
    try:
        pdf_bytes = await generate_contract_pdf(contract, db)
    except (AppException,):
        raise
    except Exception as e:
        # ✅ FIX: Use logger.exception to capture full traceback in production
        logger.exception(f"Public contract PDF failed for {contract.id}")
        raise ServerError(
            title="PDF Not Available Yet",
            message="We couldn't generate the contract PDF just now. Please try again in a moment.",
        )

    return Response(
        content=pdf_bytes, media_type="application/pdf",
        headers={"Content-Disposition": f"attachment; filename=contract-{contract.contract_number}.pdf"},
    )


@router.post("/public/{token}/sign", response_model=dict)
@limiter.limit("10/minute")
async def sign_contract_public(
    request: Request, token: str, payload: ContractSignPayload, db=Depends(get_db),
    background: BackgroundTasks = None,
):
    contract = await _load_contract_by_token(db, token)

    if contract.status == ContractStatus.void:
        raise BadRequestError(
            title="Contract Voided",
            message="This contract was cancelled by the agency. Contact them for help.",
            action=_PUBLIC_HOME,
        )
    if contract.signed_by_client:
        raise BadRequestError(
            title="Already Signed",
            message="This contract has already been signed. You can view or download it on this page.",
        )
    if not contract.handover_signed_at:
        raise BadRequestError(
            title="Handover Checklist Required",
            message="Please inspect and sign the vehicle handover checklist before signing the contract.",
        )

    now = datetime.now(timezone.utc)
    booking = await _load_booking_locked(db, contract.booking_id)

    # ✅ Signature upload (Cloudinary via storage service) — validated + capped
    signature_bytes = _decode_signature(payload)
    signature_file = UploadFile(
        filename=f"sig_{contract.id}_{int(now.timestamp())}.png",
        file=io.BytesIO(signature_bytes),
        headers={"content-type": "image/png"},
    )
    try:
        signature_url = await upload_file(file=signature_file, tenant_id=contract.tenant_id, category="compliance")
    except (AppException,):
        raise
    except Exception as e:
        # ✅ FIX: Use logger.exception to capture full traceback in production
        logger.exception(f"Signature upload failed for contract {contract.id}")
        raise ServerError(
            title="Signature Upload Failed",
            message="We couldn't save your signature. Please try signing again in a moment.",
        )
    contract.signature_image_path = signature_url

    # What they signed: the deposit and the car's insurance/excess as they are now.
    contract_terms.freeze(contract, booking, await db.get(Vehicle, booking.vehicle_id) if booking.vehicle_id else None)
    # And the price, dates, client and car: a signed contract always reads as signed.
    contract_price.freeze(contract, await contract_price.live_snapshot(db, booking))
    # And the clause wording: later edits to Business Policies never change it.
    await contract_clauses.freeze(db, contract)
    # And the template it is drawn on: a later plan change never changes it.
    await document_templates.freeze(db, contract)
    contract.signed_by_client = True
    contract.client_signed_at = now
    contract.status = ContractStatus.signed
    contract.pdf_path = None   # force fresh render with signature
    
    await ContractActivityLogger.on_signed(
        db=db,
        tenant_id=contract.tenant_id,
        user_id=None,
        contract=contract,
        booking=booking,
    )
    await db.flush()

    # ✅ Trigger Notification to the Agency (Tenant Owner)
    # Note: This is correctly placed BEFORE the final db.commit()
    try:
        target_user_id = booking.tenant.owner_id
        if target_user_id:
            await NotificationTriggers.on_contract_signed(
                db=db,
                tenant_id=contract.tenant_id,
                target_user_id=target_user_id,
                booking_number=booking.booking_number,
                client_name=booking.client.full_name if booking.client else "Client",
                booking_id=booking.id,
                contract_number=contract.contract_number,  # ✅ ADDED: Passes contract number for deep linking
            )
    except Exception as e:
        # ✅ FIX: Use logger.exception to capture full traceback in production
        logger.exception("Failed to trigger contract signed notification")

    # Signing records the client's agreement. Confirmation remains an explicit
    # action on the invoice page or in the operator dashboard.

    await db.commit()
    await set_rls_context(db, tenant_id=contract.tenant_id)
    await db.refresh(contract)

    # ✅ Invalidate caches so the dashboard flips instantly (no 300s delay)
    await invalidate_booking_cache(booking.tenant_id)
    await invalidate_vehicle_cache(booking.tenant_id)
    await invalidate_contract_cache(booking.tenant_id)

    # The original: drawn and saved after this reply, so signing never waits for it.
    if background is not None:
        background.add_task(contract_originals.keep_in_background, contract.id, contract.tenant_id,
                            request.headers.get("origin"))

    return success_with_data(
        title="Contract Signed",
        message="Thank you — your rental agreement is confirmed. The agency has been notified.",
        data={"contract_number": contract.contract_number, "signed_at": now.isoformat()},
    )


# =============================================================================
# HANDOVER CHECKLIST (completed before the contract signature when required)
# =============================================================================
@router.post("/public/{token}/handover", response_model=dict)
@limiter.limit("10/minute")
async def submit_handover_public(
    request: Request, token: str, payload: ContractHandoverPayload, db=Depends(get_db),
):
    """
    Client submits the handover checklist and a separate signature acknowledging
    the vehicle's condition and equipment at pickup.
    """
    contract = await _load_contract_by_token(db, token)

    if contract.status == ContractStatus.void:
        raise BadRequestError(
            title="Contract Voided",
            message="This contract was cancelled by the agency. Contact them for help.",
            action=_PUBLIC_HOME,
        )

    if contract.handover_signed_at:
        raise BadRequestError(
            title="Handover Already Signed",
            message="The handover checklist for this contract has already been signed and recorded.",
        )

    handover_items = list(contract.handover_items or DEFAULT_HANDOVER_ITEMS)
    if set(payload.checklist) != set(handover_items):
        raise ValidationFailedError(
            title="Checklist Changed",
            message="The handover checklist changed. Reload the page and review it again.",
            field_errors={"checklist": "The submitted items do not match this contract's checklist."},
        )

    now = datetime.now(timezone.utc)

    # ✅ Signature upload (Cloudinary via storage service) — validated + capped
    signature_bytes = _decode_signature(payload)
    signature_file = UploadFile(
        filename=f"handover_{contract.id}_{int(now.timestamp())}.png",
        file=io.BytesIO(signature_bytes),
        headers={"content-type": "image/png"},
    )
    try:
        signature_url = await upload_file(file=signature_file, tenant_id=contract.tenant_id, category="compliance")
    except (AppException,):
        raise
    except Exception:
        logger.exception(f"Handover signature upload failed for contract {contract.id}")
        raise ServerError(
            title="Signature Upload Failed",
            message="We couldn't save your signature. Please try signing again in a moment.",
        )

    # ✅ Persist the checklist + second signature + timestamp
    contract.handover_items = handover_items
    contract.handover_checklist = payload.checklist
    contract.handover_signature_image_path = signature_url
    contract.handover_signed_at = now
    contract.pdf_path = None   # force fresh PDF render so the checklist + handover signature appear

    await db.commit()
    await set_rls_context(db, tenant_id=contract.tenant_id)
    await db.refresh(contract)

    # ✅ Invalidate contract cache so the dashboard reflects the handover instantly
    await invalidate_contract_cache(contract.tenant_id)

    return success_with_data(
        title="Step 1 of 2 Done",
        message="Handover recorded. Now sign the contract below. Your rental is not confirmed until you do.",
        data={"contract_number": contract.contract_number, "handover_signed_at": now.isoformat()},
    )
