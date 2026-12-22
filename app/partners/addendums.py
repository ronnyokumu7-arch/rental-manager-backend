"""Add-ons to a signed partner contract, and notices.

Once a partner has a signed contract, money terms never change silently:
- a car assigned (or accepted from an offer) waits, earning nothing, and
- a new daily rate is stored as ``proposed_daily_rate`` while the car keeps
  earning at its current rate,
until the partner signs an add-on listing them (or the agency uploads a signed
paper copy). An add-on can also renew the lease for 1 to 12 more months. It is
sent, signed and countersigned like a contract.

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
from app.partners.contract_terms import (
    RATE_TYPES_ALL,
    TERMS_VERSION,
    applies_to,
    car_rate_terms,
    money_text,
    parties,
    template_clauses,
    terms_hash,
)
from app.partners.clause_changes import addendum_clause_text, mark_applied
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
    # (proposed_rate_type is always set together with proposed_daily_rate)
    rate_changes = [(a, v) for a, v in rows if a.agreement_id is not None and a.proposed_daily_rate is not None]
    return new_cars, rate_changes


def _takes_effect(types: set[str], has_new: bool, has_changes: bool, renewal: bool, wording: bool = False) -> str:
    """'When it takes effect', saying only what fits the cars in this add-on."""
    parts = ["The changes start once both sides have signed this add-on."]
    if has_new and "daily" in types:
        parts.append("A new car on a daily rate earns from its first trip after that.")
    if has_new and "monthly" in types:
        parts.append("A new car on a monthly rate earns from that day.")
    if has_changes and "daily" in types:
        parts.append("A new daily rate applies to trips that start after that; a trip already running keeps its rate.")
    if has_changes and "monthly" in types:
        parts.append("A new monthly rate applies from that day.")
    if renewal:
        parts.append("The renewed lease runs to its new end date.")
    if wording:
        parts.append("The new wording applies from then on.")
    return " ".join(parts)


def _changes_text(
    parent_ref: str, new_cars: list, rate_changes: list, renewal: Optional[dict] = None, wording: Optional[list] = None
) -> list[dict]:
    types = {car_rate_terms(a)["rate_type"] for a, _ in new_cars}
    types |= {car_rate_terms(a, proposed=True)["rate_type"] for a, _ in rate_changes}
    parts = []
    if renewal:
        parts.append(f"the lease is renewed to {date.fromisoformat(renewal['ends_on']):%d %b %Y}")
    if new_cars:
        parts.append(f"{len(new_cars)} {'car joins' if len(new_cars) == 1 else 'cars join'} the partnership")
    if rate_changes:
        parts.append(f"{len(rate_changes)} {'car gets' if len(rate_changes) == 1 else 'cars get'} a new rate")
    if wording:
        parts.append(f"{len(wording)} {'section' if len(wording) == 1 else 'sections'} of its wording "
                     f"{'changes' if len(wording) == 1 else 'change'}")
    return [
        {
            "title": "What this add-on changes",
            "content": f"This add-on changes contract {parent_ref}: " + " and ".join(parts) + ", as listed above.",
        },
        {
            "title": "When it takes effect",
            "content": _takes_effect(types, bool(new_cars), bool(rate_changes), bool(renewal), bool(wording)),
        },
        *addendum_clause_text(wording or []),
        {
            "title": "Everything else stays the same",
            "content": f"All other terms of contract {parent_ref} stay the same.",
        },
    ]


def _types_in(terms: dict) -> set[str]:
    """The pay types a signed contract or add-on put in place."""
    if (terms.get("version") or 1) < 2:
        return {"daily"}  # before monthly rates every car was on a daily rate
    types = {car.get("rate_type") or "daily" for car in terms.get("cars", [])}
    types |= {change.get("new_rate_type") or "daily" for change in terms.get("rate_changes", [])}
    return types


async def covered_rate_types(db: AsyncSession, parent: PartnerContract) -> set[str]:
    """Pay types whose terms the partner has already signed: the contract's and its signed add-ons'.
    A contract signed with no cars carried every clause, so it covers both."""
    if not (parent.terms or {}).get("cars") and (parent.terms or {}).get("version", 1) >= 2:
        return set(RATE_TYPES_ALL)
    rows = (
        await db.execute(
            select(PartnerContract.terms).where(
                PartnerContract.tenant_id == parent.tenant_id,
                PartnerContract.parent_id == parent.id,
                PartnerContract.kind == "addendum",
                PartnerContract.status == "signed",
            )
        )
    ).scalars().all()
    covered = _types_in(parent.terms or {})
    for terms in rows:
        covered |= _types_in(terms or {})
    return covered


async def build_addendum_terms(
    db: AsyncSession, *, tenant_id: int, partner: Partner, parent: PartnerContract, new_cars: list, rate_changes: list,
    renewal: Optional[dict] = None, clause_changes: Optional[list[dict]] = None,
) -> dict:
    """The add-on as both sides read and sign it. Holds the partner's rates only, never the client price.
    ``clause_changes`` are accepted wording changes (``clause_changes.addendum_entry``)."""
    if not new_cars and not rate_changes and not renewal and not clause_changes:
        raise BadRequestError(
            title="Nothing to add",
            message="There are no new cars, rate changes or wording changes waiting for this partner. "
            "Renew the lease, or change a car first.",
        )
    parent_ref = reference(parent)
    clauses = _changes_text(parent_ref, new_cars, rate_changes, renewal, clause_changes)
    # A first car on a pay type the partner hasn't signed for brings that type's clauses.
    incoming = {car_rate_terms(a)["rate_type"] for a, _ in new_cars}
    incoming |= {car_rate_terms(a, proposed=True)["rate_type"] for a, _ in rate_changes}
    missing = incoming - await covered_rate_types(db, parent)
    if missing:
        template, _ = await template_clauses(db, tenant_id)
        extra = [
            {"ref": c.ref, "title": c.title, "content": c.content}
            for c in template
            if c.is_active and applies_to(c.key) in missing
        ]
        clauses[-1:-1] = extra
    return {
        "version": TERMS_VERSION,
        "kind": "addendum",
        "title": f"Add-on to contract {parent_ref}",
        "parent_reference": parent_ref,
        **await parties(db, tenant_id, partner),
        "starts_on": _today().isoformat(),
        "renewal": renewal,
        "cars": [
            {
                "assignment_id": a.id,
                "plate": v.plate_number,
                "name": car_name(v.make, v.model, v.year),
                **car_rate_terms(a),
            }
            for a, v in new_cars
        ],
        "rate_changes": [_rate_change(a, v) for a, v in rate_changes],
        "clause_changes": clause_changes or [],
        "clauses": clauses,
    }


def _rate_change(a: PartnerVehicleAssignment, v: Vehicle) -> dict:
    old, new = car_rate_terms(a), car_rate_terms(a, proposed=True)
    return {
        "assignment_id": a.id,
        "plate": v.plate_number,
        "name": car_name(v.make, v.model, v.year),
        "old_rate": old["daily_rate"],
        "old_rate_type": old["rate_type"],
        "old_personal_rate": old["personal_rate"],
        "new_rate": new["daily_rate"],
        "new_rate_type": new["rate_type"],
        "new_personal_rate": new["personal_rate"],
        # What the agency actually set (None = 5% of the monthly pay), so signing applies exactly it.
        "new_personal_price_set": money_text(a.proposed_personal_rate) if a.proposed_personal_rate else None,
    }


async def replace_rate(
    db: AsyncSession, current: PartnerVehicleAssignment, new_rate: Decimal, user_id: int,
    agreement_id: Optional[int], rate_type: str = "daily", personal_rate: Optional[Decimal] = None,
) -> PartnerVehicleAssignment:
    """Close the car's current assignment and open one at ``new_rate``. Running trips keep their frozen rate.
    A monthly car's days before today stay with the old row; from today they earn at the new one."""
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
        rate_type=rate_type,
        personal_rate=personal_rate if rate_type == "monthly" else None,
        earns_from=_today() if agreement_id else None,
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
            a.earns_from = _today()
    for change in terms.get("rate_changes", []):
        a = await _open_assignment(db, contract, change["assignment_id"])
        if a is None:
            continue
        new_rate = Decimal(change["new_rate"])
        new_type = change.get("new_rate_type") or "daily"
        set_price = change.get("new_personal_price_set")
        new_personal = Decimal(set_price) if set_price else None
        a.proposed_daily_rate = a.proposed_rate_type = a.proposed_personal_rate = None
        await db.flush()  # a proposal is all-or-nothing in the database
        if (a.daily_rate, a.rate_type, a.personal_rate) != (new_rate, new_type, new_personal):
            await replace_rate(db, a, new_rate, user_id, a.agreement_id or agreement.id, new_type, new_personal)
    renewal = terms.get("renewal")
    if renewal:
        agreement.lease_ends_on = date.fromisoformat(renewal["ends_on"])
        agreement.lease_reminded = None
    await mark_applied(db, contract)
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
