"""Add-ons to a signed partner contract, and notices.

Once a partner has a signed contract, money terms never change silently:
- a car assigned (or accepted from an offer) waits, earning nothing, and
- a new daily rate is stored as ``proposed_daily_rate`` while the car keeps
  earning at its current rate,
until the partner signs an add-on listing them (or the agency uploads a signed
paper copy). The add-on is sent, signed and countersigned like a contract.

Taking a car back needs no signature (the contract's notice rules apply); it
creates a ``notice`` the partner can read and download.
"""
from datetime import date
from decimal import Decimal
from typing import Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import BadRequestError
from app.models.vehicles import Vehicle
from app.partners.earnings import PLATFORM_TZ
from app.partners.contract_terms import TERMS_VERSION, money_text, parties, terms_hash
from app.partners.contracts import reference
from app.partners.models import Partner, PartnerAgreement, PartnerContract, PartnerVehicleAssignment
from app.partners.portal.wording import car_name
from app.partners.security import utcnow


def _today() -> date:
    return utcnow().astimezone(PLATFORM_TZ).date()


async def pending_changes(db: AsyncSession, tenant_id: int, partner_id: int) -> tuple[list[tuple], list[tuple]]:
    """(new cars, rate changes) waiting for the partner's signature, as (assignment, vehicle) pairs."""
    rows = (
        await db.execute(
            select(PartnerVehicleAssignment, Vehicle)
            .join(Vehicle, Vehicle.id == PartnerVehicleAssignment.vehicle_id)
            .where(
                PartnerVehicleAssignment.tenant_id == tenant_id,
                PartnerVehicleAssignment.partner_id == partner_id,
                PartnerVehicleAssignment.unassigned_at.is_(None),
            )
            .order_by(PartnerVehicleAssignment.assigned_at, PartnerVehicleAssignment.id)
        )
    ).all()
    new_cars = [(a, v) for a, v in rows if a.agreement_id is None]
    rate_changes = [(a, v) for a, v in rows if a.agreement_id is not None and a.proposed_daily_rate is not None]
    return new_cars, rate_changes


def _changes_text(parent_ref: str, new_cars: list, rate_changes: list) -> list[dict]:
    parts = []
    if new_cars:
        parts.append(f"{len(new_cars)} {'car joins' if len(new_cars) == 1 else 'cars join'} the partnership")
    if rate_changes:
        parts.append(f"{len(rate_changes)} {'car gets' if len(rate_changes) == 1 else 'cars get'} a new daily rate")
    return [
        {
            "title": "What this add-on changes",
            "content": f"This add-on changes contract {parent_ref}: " + " and ".join(parts) + ", as listed above.",
        },
        {
            "title": "When it takes effect",
            "content": (
                "The changes start once both sides have signed this add-on. A new car earns from its first trip "
                "after that. A new rate applies to trips that start after that; a trip already running keeps "
                "its rate."
            ),
        },
        {
            "title": "Everything else stays the same",
            "content": f"All other terms of contract {parent_ref} stay the same.",
        },
    ]


async def build_addendum_terms(
    db: AsyncSession, *, tenant_id: int, partner: Partner, parent: PartnerContract, new_cars: list, rate_changes: list
) -> dict:
    """The add-on as both sides read and sign it. Holds the partner's rates only, never the client price."""
    if not new_cars and not rate_changes:
        raise BadRequestError(
            title="Nothing to add",
            message="There are no new cars or rate changes waiting for this partner.",
        )
    parent_ref = reference(parent)
    return {
        "version": TERMS_VERSION,
        "kind": "addendum",
        "title": f"Add-on to contract {parent_ref}",
        "parent_reference": parent_ref,
        **await parties(db, tenant_id, partner),
        "starts_on": _today().isoformat(),
        "cars": [
            {
                "assignment_id": a.id,
                "plate": v.plate_number,
                "name": car_name(v.make, v.model, v.year),
                "daily_rate": money_text(a.daily_rate),
            }
            for a, v in new_cars
        ],
        "rate_changes": [
            {
                "assignment_id": a.id,
                "plate": v.plate_number,
                "name": car_name(v.make, v.model, v.year),
                "old_rate": money_text(a.daily_rate),
                "new_rate": money_text(a.proposed_daily_rate),
            }
            for a, v in rate_changes
        ],
        "clauses": _changes_text(parent_ref, new_cars, rate_changes),
    }


async def replace_rate(
    db: AsyncSession, current: PartnerVehicleAssignment, new_rate: Decimal, user_id: int,
    agreement_id: Optional[int],
) -> PartnerVehicleAssignment:
    """Close the car's current assignment and open one at ``new_rate``. Running trips keep their frozen rate."""
    now = utcnow()
    current.unassigned_at = now
    current.unassigned_by = user_id
    await db.flush()  # free the one-open-row slot before opening the new row
    replacement = PartnerVehicleAssignment(
        tenant_id=current.tenant_id,
        partner_id=current.partner_id,
        vehicle_id=current.vehicle_id,
        agreement_id=agreement_id,
        daily_rate=new_rate,
        assigned_at=now,
        created_by=user_id,
    )
    db.add(replacement)
    await db.flush()
    return replacement


async def apply_addendum(db: AsyncSession, contract: PartnerContract, agreement: PartnerAgreement, user_id: int) -> None:
    """Make a signed add-on's changes real: exactly what the partner signed, nothing more."""
    terms = contract.terms or {}
    for car in terms.get("cars", []):
        a = await _open_assignment(db, contract, car["assignment_id"])
        if a is not None and a.agreement_id is None:
            a.agreement_id = agreement.id
    for change in terms.get("rate_changes", []):
        a = await _open_assignment(db, contract, change["assignment_id"])
        if a is None:
            continue
        new_rate = Decimal(change["new_rate"])
        a.proposed_daily_rate = None
        if a.daily_rate != new_rate:
            await replace_rate(db, a, new_rate, user_id, a.agreement_id or agreement.id)
    await db.flush()


async def _open_assignment(db: AsyncSession, contract: PartnerContract, assignment_id: int) -> Optional[PartnerVehicleAssignment]:
    return (
        await db.execute(
            select(PartnerVehicleAssignment)
            .where(
                PartnerVehicleAssignment.id == assignment_id,
                PartnerVehicleAssignment.tenant_id == contract.tenant_id,
                PartnerVehicleAssignment.partner_id == contract.partner_id,
                PartnerVehicleAssignment.unassigned_at.is_(None),
            )
            .with_for_update()
        )
    ).scalar_one_or_none()


async def record_take_back(
    db: AsyncSession, *, user_id: int, signer: str, partner: Partner, parent: PartnerContract,
    agreement: PartnerAgreement, vehicle: Vehicle, rate: Decimal,
) -> PartnerContract:
    """A notice in the partner's contract history that a car left the partnership."""
    parent_ref = reference(parent)
    today = _today()
    terms = {
        "version": TERMS_VERSION,
        "kind": "notice",
        "title": "Notice: car taken back",
        "parent_reference": parent_ref,
        **await parties(db, partner.tenant_id, partner),
        "starts_on": today.isoformat(),
        "cars": [],
        "removed_cars": [
            {"plate": vehicle.plate_number, "name": car_name(vehicle.make, vehicle.model, vehicle.year),
             "daily_rate": money_text(rate)},
        ],
        "clauses": [
            {
                "title": "What happened",
                "content": (
                    f"The agency took back {vehicle.plate_number} on {today:%d %b %Y}. It no longer earns under "
                    f"contract {parent_ref}. Money it earned before this date is paid as usual."
                ),
            },
            {"title": "Everything else stays the same", "content": f"All other terms of contract {parent_ref} stay the same."},
        ],
    }
    now = utcnow()
    notice = PartnerContract(
        tenant_id=partner.tenant_id, partner_id=partner.id, kind="notice", parent_id=parent.id,
        method="digital", status="signed", starts_on=today, terms=terms, terms_hash=terms_hash(terms),
        sent_at=now, sent_by=user_id, agency_signed_at=now, agency_signed_by=user_id, agency_signer_name=signer,
        agreement_id=agreement.id, created_by=user_id,
    )
    db.add(notice)
    await db.flush()
    return notice
