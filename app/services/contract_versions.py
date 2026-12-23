"""Contract versions: what the client signed stays on record when dates change.

retire_signed_version() is called BEFORE the booking's dates and price change:
  - an unsigned contract needs nothing (it always shows the booking as it is now);
  - a contract the client signed is copied into contract_versions as it was
    signed (dates, days, price, signature), then goes back for signing as the
    next version. The signing link stays the same, and the car checklist the
    client signed at pickup is kept (the car hasn't changed).

render_version_pdf() redraws an earlier version from that copy, so it reads
exactly as it did when it was signed. Nothing is stored or changed by it.
"""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from typing import Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.errors import NotFoundError
from app.models.bookings import Booking
from app.models.contract_versions import ContractVersion
from app.models.contracts import Contract, ContractStatus


def client_signed(contract: Contract) -> bool:
    return bool(contract.signed_by_client or contract.status == ContractStatus.signed)


async def booking_contract(db: AsyncSession, booking: Booking, *, lock: bool = False) -> Optional[Contract]:
    stmt = select(Contract).where(Contract.booking_id == booking.id, Contract.tenant_id == booking.tenant_id)
    if lock:
        stmt = stmt.with_for_update()
    return (await db.execute(stmt)).scalars().first()


async def retire_signed_version(
    db: AsyncSession,
    booking: Booking,
    *,
    reason: str,
    user_id: Optional[int],
) -> Optional[ContractVersion]:
    """Keep the signed version and send the contract back for signing. Flush-only.
    Returns the kept version, or None when there was nothing signed to keep."""
    contract = await booking_contract(db, booking, lock=True)
    if not contract or contract.status == ContractStatus.void:
        return None
    if not client_signed(contract):
        contract.pdf_path = None        # its saved PDF has the old dates: draw it again
        return None

    kept = ContractVersion(
        tenant_id=contract.tenant_id,
        contract_id=contract.id,
        booking_id=booking.id,
        version=contract.version or 1,
        pickup_at=booking.pickup_at or booking.start_date,
        return_at=booking.scheduled_return_at or booking.end_date,
        billable_days=booking.billable_days,
        daily_rate=booking.daily_rate,
        total_amount=booking.total_amount,
        currency_code=booking.currency_code or "KES",
        signature_image_path=contract.signature_image_path,
        client_signed_at=contract.client_signed_at or contract.signed_at,
        signed_terms=contract.signed_terms,
        reason=reason[:300],
        replaced_by=user_id,
        created_by=user_id,
    )
    db.add(kept)

    contract.version = (contract.version or 1) + 1
    contract.signed_by_client = False
    contract.client_signed_at = None
    contract.signature_image_path = None
    contract.signed_at = None
    contract.signed_terms = None        # the new version shows the live figures until signed
    contract.status = ContractStatus.sent
    contract.pdf_path = None            # the next download shows the new dates
    now = datetime.now(timezone.utc)
    if not contract.share_token or (contract.share_token_expires_at and contract.share_token_expires_at <= now):
        contract.share_token = str(uuid.uuid4())
    contract.share_token_expires_at = now + timedelta(days=30)
    await db.flush()
    return kept


async def versions_for(db: AsyncSession, contract: Contract) -> list[ContractVersion]:
    return list(
        (
            await db.execute(
                select(ContractVersion)
                .where(ContractVersion.contract_id == contract.id, ContractVersion.tenant_id == contract.tenant_id)
                .order_by(ContractVersion.version.desc())
            )
        ).scalars().all()
    )


async def render_version_pdf(db: AsyncSession, contract_id: int, tenant_id: int, version: int) -> bytes:
    """Draw an earlier signed version. The booking and contract are lent the old
    values in memory only (no flush), then everything is rolled back."""
    from app.services.contract_pdf import generate_contract_pdf

    kept = (
        await db.execute(
            select(ContractVersion).where(
                ContractVersion.contract_id == contract_id,
                ContractVersion.tenant_id == tenant_id,
                ContractVersion.version == version,
            )
        )
    ).scalars().first()
    if not kept:
        raise NotFoundError(title="Version Not Found", message="We couldn't find that version of the contract.")

    contract = (
        await db.execute(
            select(Contract)
            .options(selectinload(Contract.booking))
            .where(Contract.id == contract_id, Contract.tenant_id == tenant_id)
        )
    ).scalars().first()
    if not contract or not contract.booking:
        raise NotFoundError(title="Contract Not Found", message="We couldn't find this contract.")

    try:
        with db.no_autoflush:
            booking = contract.booking
            booking.pickup_at = booking.start_date = kept.pickup_at
            booking.scheduled_return_at = booking.end_date = kept.return_at
            booking.billable_days = kept.billable_days
            booking.daily_rate = kept.daily_rate
            booking.total_amount = kept.total_amount
            contract.signed_by_client = True
            contract.status = ContractStatus.signed
            contract.signature_image_path = kept.signature_image_path
            contract.client_signed_at = kept.client_signed_at
            contract.signed_terms = kept.signed_terms
            return await generate_contract_pdf(contract, db)
    finally:
        await db.rollback()
