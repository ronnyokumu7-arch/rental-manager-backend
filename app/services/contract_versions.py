"""Contract versions: what the client signed stays on record when things change.

A signed contract always reads as it was signed: price lines, dates, client, car
(app/services/contract_price.py saves them with the signature). When the booking
changes, a NEW version is made for the client to sign:
  - dates changed (booking_factory.apply_change);
  - the invoiced price changed (retire_if_price_changed);
  - staff regenerate the contract (services/contracts.py), which picks up any
    other change to the booking.

retire_signed_version() copies the signed contract into contract_versions, then
the contract goes back for signing as the next version, on the same link. An
unsigned contract needs nothing: it always shows the booking as it is now.

render_version_pdf() redraws an earlier version from that copy, so it reads
exactly as it did when it was signed. Nothing is stored or changed by it.
"""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.errors import NotFoundError
from app.companies.payer import is_company_trip
from app.models.bookings import Booking, BookingStatus
from app.models.contract_versions import ContractVersion
from app.models.contracts import Contract, ContractStatus
from app.models.vehicles import Vehicle
from app.services import contract_clauses, contract_price, contract_terms, document_templates


# Where a kept version stores its car checklist (in signed_terms).
HANDOVER = "handover"


def _time(value: Optional[str]) -> Optional[datetime]:
    return datetime.fromisoformat(value) if value else None


async def _vehicle(db: AsyncSession, booking: Booking) -> Optional[Vehicle]:
    if not booking.vehicle_id:
        return None
    return (await db.execute(select(Vehicle).where(Vehicle.id == booking.vehicle_id))).scalars().first()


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
    before: Optional[dict] = None,
) -> Optional[ContractVersion]:
    """Keep the signed version and send the contract back for signing. Flush-only.
    Returns the kept version, or None when there was nothing signed to keep.

    `before`: the booking as it was before the change, for contracts signed
    before the contract kept its own copy. Left out: the booking as it is now
    (so call this before changing it)."""
    contract = await booking_contract(db, booking, lock=True)
    if not contract or contract.status == ContractStatus.void:
        return None
    if not client_signed(contract):
        contract.pdf_path = None        # its saved PDF has the old dates: draw it again
        return None

    signed = contract_price.signed_snapshot(contract) or before or await contract_price.live_snapshot(db, booking)
    vehicle = await _vehicle(db, booking)
    facts, price = signed["booking"], signed["price"]
    kept = ContractVersion(
        tenant_id=contract.tenant_id,
        contract_id=contract.id,
        booking_id=booking.id,
        version=contract.version or 1,
        pickup_at=_time(facts["start_date"]),
        return_at=_time(facts["end_date"]),
        billable_days=facts["billable_days"],
        daily_rate=Decimal(facts["daily_rate"]) if facts["daily_rate"] else None,
        total_amount=Decimal(price["total"]),
        currency_code=price["currency"],
        signature_image_path=contract.signature_image_path,
        client_signed_at=contract.client_signed_at or contract.signed_at,
        signed_terms={
            **contract_terms.terms_for(contract, booking, vehicle),
            contract_price.SNAPSHOT: signed,
            # The checklist signed with this version (a later one may have another car).
            HANDOVER: {
                "items": contract.handover_items,
                "checklist": contract.handover_checklist,
                "signature": contract.handover_signature_image_path,
                "signed_at": contract.handover_signed_at.isoformat() if contract.handover_signed_at else None,
            },
        },
        # The clause wording that version was signed with.
        signed_clauses=await contract_clauses.for_version(db, contract),
        # And the template it was drawn on (empty: Classic 1, signed before templates).
        template=contract.template or (document_templates.CLASSIC if contract.signed_by_client else None),
        template_source=contract.template_source,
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
    contract.signed_clauses = None      # and the live clause wording until signed
    contract.template = None            # and the agency's template until signed
    contract.template_source = None
    contract.status = ContractStatus.sent
    contract.pdf_path = None            # the next download shows the new dates
    now = datetime.now(timezone.utc)
    if not contract.share_token or (contract.share_token_expires_at and contract.share_token_expires_at <= now):
        contract.share_token = str(uuid.uuid4())
    contract.share_token_expires_at = now + timedelta(days=30)
    await db.flush()
    return kept


async def price_before(db: AsyncSession, booking: Booking) -> dict:
    """Call before changing an invoice; give the result to retire_if_price_changed."""
    return await contract_price.live_snapshot(db, booking)


async def retire_if_price_changed(
    db: AsyncSession, booking: Booking, before: dict, *, user_id: Optional[int]
) -> Optional[ContractVersion]:
    """After an invoice change, before the commit: if the booking's charge moved,
    a signed contract is kept as signed and a new version goes out with the new
    price. A finished or cancelled booking has nothing left to sign. Flush-only."""
    if booking.status not in (BookingStatus.pending, BookingStatus.confirmed, BookingStatus.active):
        return None
    if is_company_trip(booking):
        return None            # the driver signed a contract without prices: nothing they signed changed
    await db.flush()          # sessions here don't flush by themselves
    after = await contract_price.live_snapshot(db, booking)
    if contract_price.same_price(before, after):
        return None
    signed = contract_price.signed_snapshot(await booking_contract(db, booking)) or before
    if contract_price.same_price(signed, after):
        return None            # back to exactly what was signed
    old, new = signed["price"], after["price"]
    words = f"Price changed from {old['currency']} {Decimal(old['total']):,.2f} to {new['currency']} {Decimal(new['total']):,.2f}"
    return await retire_signed_version(
        db, booking, reason=words.replace(".00", ""), user_id=user_id, before=before
    )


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


async def _terms_as_signed(db: AsyncSession, contract: Contract, booking: Booking) -> dict:
    """For versions with no saved terms: today's deposit, and never an excess
    clause they weren't signed with (contract_terms.terms_for)."""
    contract.signed_by_client, contract.signed_terms = True, None
    return contract_terms.terms_for(contract, booking, await _vehicle(db, booking))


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
            terms = dict(kept.signed_terms or {})
            handover = terms.pop(HANDOVER, None)
            if contract_price.SNAPSHOT not in terms:
                # Kept before the whole contract was: its dates and total, never today's invoices.
                terms = {
                    **(terms or await _terms_as_signed(db, contract, booking)),
                    contract_price.SNAPSHOT: await contract_price.snapshot_at_total(
                        db, booking, kept.total_amount, kept.currency_code
                    ),
                }
            contract.version = kept.version
            contract.signed_by_client = True
            contract.status = ContractStatus.signed
            contract.signature_image_path = kept.signature_image_path
            contract.client_signed_at = kept.client_signed_at
            contract.signed_terms = terms
            contract.signed_clauses = kept.signed_clauses  # its own wording (None: the live one)
            contract.template = kept.template or document_templates.CLASSIC  # its own look
            if handover:
                contract.handover_items = handover["items"]
                contract.handover_checklist = handover["checklist"]
                contract.handover_signature_image_path = handover["signature"]
                contract.handover_signed_at = _time(handover["signed_at"])
            return await generate_contract_pdf(contract, db)
    finally:
        await db.rollback()
