"""
Contract creation for bookings.

✅ LIFECYCLE:
  - ensure_contract_for_booking → auto-called on booking creation / confirm
    (idempotent, flush-only; caller commits atomically).
  - create_contract_for_booking → manual path (commits on its own).
"""
import os
from typing import Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.errors import BadRequestError, NotFoundError
from app.models.contracts import Contract, ContractStatus
from app.models.bookings import Booking
from app.models.vehicles import Vehicle  # ✅ NEW: for the handover snapshot
from app.services.number_generator import generate_contract_number

CONTRACTS_DIR = "storage/contracts"


def _ensure_dir():
    os.makedirs(CONTRACTS_DIR, exist_ok=True)


async def _snapshot_handover_items(db: AsyncSession, booking: Booking) -> list:
    """
    ✅ Freeze the vehicle's CURRENT feature list into the contract at creation.
    Uses an explicit SELECT (not booking.vehicle) so it works regardless of what
    the caller eager-loaded — no lazy-load / MissingGreenlet risk in async.
    Returns [] when the vehicle has no features configured.
    """
    vehicle = (await db.execute(
        select(Vehicle).where(Vehicle.id == booking.vehicle_id)
    )).scalars().first()
    return list(vehicle.features) if vehicle and vehicle.features else []


# =============================================================================
# ✅ LIFECYCLE: idempotent lookup + flush-only create (caller commits)
# =============================================================================
async def get_booking_contract(db: AsyncSession, booking_id: int) -> Optional[Contract]:
    """Return the booking's contract (latest), if any."""
    stmt = (
        select(Contract)
        .where(Contract.booking_id == booking_id)
        .order_by(Contract.created_at.desc())
    )
    return (await db.execute(stmt)).scalars().first()


async def ensure_contract_for_booking(booking: Booking, db: AsyncSession) -> Contract:
    """
    Creates the contract if none exists (idempotent), called when a booking is
    created or materialized from an accepted quotation.

    - FLUSH only — the caller commits the contract atomically with the booking.
    - Returns the existing contract if one already exists (no duplicates).
    """
    existing = await get_booking_contract(db, booking.id)
    if existing:
        return existing

    contract_number = await generate_contract_number(db, booking.tenant_id)
    contract = Contract(
        booking_id=booking.id,
        tenant_id=booking.tenant_id,
        contract_number=contract_number,
        status=ContractStatus.draft,
        handover_items=await _snapshot_handover_items(db, booking),  # ✅ snapshot features
    )
    db.add(contract)
    await db.flush()      # caller commits
    return contract


# =============================================================================
# EXISTING: manual creation (commits on its own)
# =============================================================================
async def create_contract_for_booking(booking: Booking, db: AsyncSession) -> Contract:
    """Create contract row instantly - NO PDF generation."""
    _ensure_dir()

    contract_number = await generate_contract_number(db, booking.tenant_id)

    contract = Contract(
        booking_id=booking.id,
        tenant_id=booking.tenant_id,
        contract_number=contract_number,
        status=ContractStatus.draft,
        handover_items=await _snapshot_handover_items(db, booking),  # ✅ snapshot features
    )
    db.add(contract)
    await db.commit()
    await db.refresh(contract)
    return contract


async def render_and_store_contract_pdf(contract_id: int) -> None:
    """Background PDF renderer - uses its own DB session."""
    from app.db.database import AsyncSessionLocal, set_system_rls_context
    from app.services.contract_pdf import generate_contract_pdf

    async with AsyncSessionLocal() as db:
        await set_system_rls_context(db)
        # ✅ FIXED: Eager-load booking/client/vehicle — generate_contract_pdf needs them.
        stmt = select(Contract).options(
            selectinload(Contract.booking).selectinload(Booking.client),
            selectinload(Contract.booking).selectinload(Booking.vehicle),
        ).where(Contract.id == contract_id)
        result = await db.execute(stmt)
        contract = result.scalars().unique().first()

        if not contract:
            return

        # Skip if already rendered
        if contract.pdf_path and os.path.exists(contract.pdf_path):
            return

        try:
            _ensure_dir()
            pdf_bytes = await generate_contract_pdf(contract, db)
            filepath = os.path.join(CONTRACTS_DIR, f"{contract.contract_number}.pdf")
            with open(filepath, "wb") as f:
                f.write(pdf_bytes)

            contract.pdf_path = filepath
            await db.commit()
            print(f"✅ Contract PDF generated (background): {filepath}")
        except Exception as e:
            await db.rollback()
            print(f"❌ Background PDF generation failed: {e}")


async def regenerate_contract_for_booking(
    booking_id: int,
    tenant_id: int,
    db: AsyncSession
) -> Contract:
    """Replace an unsigned contract atomically with a fresh booking snapshot."""
    booking_stmt = select(Booking).where(
        Booking.id == booking_id,
        Booking.tenant_id == tenant_id
    )
    booking = (await db.execute(booking_stmt)).scalars().first()
    if not booking:
        raise NotFoundError(
            title="Booking Not Found",
            message="We couldn't find this booking, or you may not have access to it.",
        )

    existing_stmt = select(Contract).where(
        Contract.booking_id == booking_id,
        Contract.tenant_id == tenant_id
    ).with_for_update()
    existing = (await db.execute(existing_stmt)).scalars().first()
    old_pdf_path = existing.pdf_path if existing else None
    # The client may already hold a link to this contract. Carry it over so the
    # refreshed contract opens from the same link instead of a dead one.
    kept_link = (
        (existing.share_token, existing.share_token_expires_at, existing.status)
        if existing and existing.share_token
        else None
    )

    if existing:
        if (
            existing.status == ContractStatus.signed
            or existing.signed_by_client
            or existing.signed_at
            or existing.client_signed_at
            or existing.handover_signed_at
        ):
            raise BadRequestError(
                title="Signed Contract Locked",
                message="A signed contract cannot be regenerated.",
            )
        await db.delete(existing)
        await db.flush()

    contract = await ensure_contract_for_booking(booking, db)
    if kept_link:
        contract.share_token, contract.share_token_expires_at, old_status = kept_link
        if old_status == ContractStatus.sent:
            contract.status = ContractStatus.sent
    await db.commit()
    await db.refresh(contract)

    if old_pdf_path and os.path.exists(old_pdf_path):
        try:
            os.remove(old_pdf_path)
        except OSError:
            pass

    return contract
