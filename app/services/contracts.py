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
from app.models.bookings import Booking, BookingStatus
from app.models.vehicles import Vehicle  # ✅ NEW: for the handover snapshot
from app.services import contract_price, contract_terms, contract_versions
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
    db: AsyncSession,
    *,
    user_id: Optional[int] = None,
) -> Contract:
    """Make the contract again from the booking as it is now.

    Signed: the signed contract is kept exactly as it was, and a new version with
    every change since goes back to the client to sign.
    Not signed: replaced with a fresh one (or refreshed in place when it already
    has signed versions or a signed car checklist, so those are never lost)."""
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

    if existing and contract_versions.client_signed(existing):
        return await _new_version_of_signed(db, booking, existing, user_id=user_id)
    if existing and (existing.handover_signed_at or (existing.version or 1) > 1):
        existing.pdf_path = None
        if existing.status == ContractStatus.void:
            existing.status = ContractStatus.draft
        if not existing.handover_signed_at:
            existing.handover_items = await _snapshot_handover_items(db, booking)
        await db.commit()
        await db.refresh(existing)
        return existing

    old_pdf_path = existing.pdf_path if existing else None
    # The client may already hold a link to this contract. Carry it over so the
    # refreshed contract opens from the same link instead of a dead one.
    kept_link = (
        (existing.share_token, existing.share_token_expires_at, existing.status)
        if existing and existing.share_token
        else None
    )

    if existing:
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


async def new_car_checklist(db: AsyncSession, booking: Booking) -> None:
    """Another car: its own checklist has to be checked and signed. Not on a
    contract that stays signed (that one keeps what was signed)."""
    contract = await contract_versions.booking_contract(db, booking)
    if not contract or contract_versions.client_signed(contract):
        return
    contract.handover_items = await _snapshot_handover_items(db, booking)
    contract.handover_checklist = None
    contract.handover_signature_image_path = None
    contract.handover_signed_at = None


async def _new_version_of_signed(
    db: AsyncSession, booking: Booking, contract: Contract, *, user_id: Optional[int]
) -> Contract:
    if booking.status == BookingStatus.cancelled:
        raise BadRequestError(
            title="Booking Cancelled",
            message="This booking was cancelled, so there is nothing new to sign. The signed contract stays as it is.",
        )
    signed = contract_price.signed_snapshot(contract)
    if signed:
        vehicle = (await db.execute(select(Vehicle).where(Vehicle.id == booking.vehicle_id))).scalars().first()
        terms = {k: v for k, v in (contract.signed_terms or {}).items() if k != contract_price.SNAPSHOT}
        if (
            contract_price.same(signed, await contract_price.live_snapshot(db, booking))
            and terms == contract_terms.live_terms(booking, vehicle)
        ):
            raise BadRequestError(
                title="Nothing Has Changed",
                message="The signed contract already matches this booking, so there is no new version to make.",
            )
    await contract_versions.retire_signed_version(
        db, booking, reason="New version made from the booking's latest details", user_id=user_id
    )
    if signed and (signed.get("vehicle") or {}).get("id") != booking.vehicle_id:
        await new_car_checklist(db, booking)
    await db.commit()
    await db.refresh(contract)
    return contract
