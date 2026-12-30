# app/routers/contract/management.py
"""
✅ CONTRACT MANAGEMENT — list / get / pdf (fast path from stored file).

✅ ERROR SYSTEM: typed AppException subclasses (app.core.errors).
✅ AUDIT (Phase B): PDF read/regeneration failures → typed ServerError
   (was: raw 500 on IO error or browser-pool outage).
"""

from fastapi import APIRouter, Depends, Query, Request, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.config import get_settings
from app.core.errors import AppException, NotFoundError, ServerError
from app.core.limiter import limiter
from app.db.database import get_db
from app.dependencies.auth import get_current_user
from app.models.bookings import Booking
from app.models.contracts import Contract, ContractStatus
from app.models.users import User
from app.schemas.contract import ContractOut
from app.schemas.pagination import PaginatedResponse, paginate_items
from app.services.cache import get_cached_contract_list, set_cached_contract_list, invalidate_contract_cache
from app.services.contract_pdf import generate_contract_pdf
from ._helpers import get_authorized_contract_async

router = APIRouter()
settings = get_settings()


@router.get("/", response_model=PaginatedResponse[ContractOut])
@limiter.limit("60/minute")
async def list_contracts(
    request: Request,
    booking_id: int | None = None,
    contract_status: ContractStatus | None = None,
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    # ✅ Tenant-scoped caching
    cached = await get_cached_contract_list(current_user.tenant_id, booking_id, contract_status)
    if cached is not None:
        return paginate_items(cached, total=len(cached), page=page, page_size=page_size)

    stmt = select(Contract).options(
        selectinload(Contract.booking).selectinload(Booking.client)
    ).where(Contract.tenant_id == current_user.tenant_id)
    
    if booking_id is not None:
        stmt = stmt.where(Contract.booking_id == booking_id)
    if contract_status is not None:
        stmt = stmt.where(Contract.status == contract_status)
        
    stmt = stmt.order_by(Contract.created_at.desc())
    result = await db.execute(stmt)
    contracts = result.scalars().unique().all()
    
    await set_cached_contract_list(current_user.tenant_id, booking_id, contract_status, contracts)
    return paginate_items(contracts, total=len(contracts), page=page, page_size=page_size)


@router.get("/{contract_id}", response_model=ContractOut)
@limiter.limit("60/minute")
async def get_contract(
    request: Request,
    contract_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    contract = await get_authorized_contract_async(contract_id, current_user, db)
    
    # Eager load for Pydantic serialization
    stmt = select(Contract).options(
        selectinload(Contract.booking).selectinload(Booking.client)
    ).where(Contract.id == contract.id)
    result = await db.execute(stmt)
    contract = result.scalars().unique().first()

    # ✅ FIXED: guard against race-condition deletion → clean 404 instead of 500
    if not contract:
        raise NotFoundError(
            title="Contract Not Found",
            message="We couldn't find this contract, or you may not have access to it.",
        )
    return contract


@router.get("/{contract_id}/pdf")
@limiter.limit("30/minute")
async def download_contract_pdf(
    request: Request,
    contract_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    contract = await get_authorized_contract_async(contract_id, current_user, db)

    # Always drawn now: a PDF saved earlier may show an older price or dates.
    try:
        pdf_bytes = await generate_contract_pdf(contract, db)
    except (AppException,):
        raise
    except Exception as e:
        print(f"⚠️ Contract PDF generation failed for {contract.id}: {e}")
        raise ServerError(
            title="PDF Not Available Yet",
            message="We couldn't generate the contract PDF just now. Please try again in a moment.",
        )

    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": f"attachment; filename=contract-{contract.contract_number}.pdf"}
    )


@router.get("/{contract_id}/versions/{version}/pdf")
@limiter.limit("20/minute")
async def download_contract_version_pdf(
    request: Request,
    contract_id: int,
    version: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """An earlier version the client signed, drawn exactly as it was signed."""
    from app.services.contract_versions import render_version_pdf

    contract = await get_authorized_contract_async(contract_id, current_user, db)
    number = contract.contract_number
    tenant_id = contract.tenant_id
    try:
        pdf_bytes = await render_version_pdf(db, contract_id, tenant_id, version)
    except (AppException,):
        raise
    except Exception as e:
        print(f"⚠️ Contract version PDF failed for {contract_id} v{version}: {e}")
        raise ServerError(
            title="PDF Not Available Yet",
            message="We couldn't draw that version just now. Please try again in a moment.",
        )
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": f"attachment; filename=contract-{number}-v{version}.pdf"},
    )


@router.get("/{contract_id}/versions/{version}/original")
@limiter.limit("20/minute")
async def download_contract_original(
    request: Request,
    contract_id: int,
    version: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """The original PDF the client signed for this version, exactly as saved at
    signing (app/services/contract_originals.py). Not a new drawing."""
    from app.services import contract_originals

    contract = await get_authorized_contract_async(contract_id, current_user, db)
    original = await contract_originals.original_of(db, contract.id, version)
    if original is None and version == (contract.version or 1) and contract_originals.eligible(contract):
        # Saving after signing didn't finish (the server restarted): save it now.
        original = await contract_originals.keep(db, contract)
        await db.commit()
        if original is not None:
            await db.refresh(original)
            await db.refresh(contract)
    if original is None:
        raise NotFoundError(
            title="No Original Kept",
            message="This version was signed before originals were kept. Download it to see it as signed.",
        )
    pdf = await contract_originals.fetch(original)
    if pdf is None:
        raise ServerError(
            title="Original Not Available",
            message="We couldn't open the original just now. Please try again in a moment.",
        )
    return Response(
        content=pdf,
        media_type="application/pdf",
        headers={"Content-Disposition": f"attachment; filename=contract-{contract.contract_number}-v{version}-original.pdf"},
    )
