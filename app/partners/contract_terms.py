"""The partner contract's wording, and the frozen copy each contract carries.

Simple English on purpose: short sentences, one idea per clause, no legal
jargon. Agencies can edit, hide, add and reorder clauses; until they save
their own version they use ``DEFAULT_CLAUSES``.

``build_terms`` assembles exactly what both sides read and sign: the parties,
the start date, lease period and payday, each car with the PARTNER's daily or
monthly rate and (monthly cars) personal-use price (never the client price),
and the clauses. ``terms_hash`` fingerprints it so any later
change to a sent contract is detectable.
"""
import hashlib
import json
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.tenant_profile import TenantProfile
from app.models.tenants import Tenant
from app.partners.models import Partner, PartnerContractClause
from app.partners.portal.wording import car_name

TERMS_VERSION = 2  # 2: lease period, monthly rates and personal-use prices
MAX_CLAUSES = 40
MAX_TITLE = 200
MAX_CONTENT = 5000


@dataclass(frozen=True)
class Clause:
    key: Optional[str]
    title: str
    content: str
    is_active: bool = True


DEFAULT_CLAUSES: tuple[Clause, ...] = (
    Clause("parties", "Who this agreement is between", (
        "This agreement is between the Agency and the Partner named above. "
        "The Partner owns the cars listed in this agreement. "
        "The Agency rents them out to its clients. "
        "The Partner stays the owner of the cars at all times."
    )),
    Clause("rates", "Cars and rates", (
        "The cars and the Partner's rate for each car are listed above. Each car is on a daily or a monthly rate. "
        "On a daily rate, the Agency pays the Partner that rate for every day the car is out on a trip. "
        "On a monthly rate, the Agency pays the Partner that amount every month, whether the car worked or not. "
        "The Agency sets the price its clients pay; that price is not part of this agreement. "
        "A rate can only change when both sides agree in writing. "
        "A change never affects a trip that has already started."
    )),
    Clause("monthly", "Cars on a monthly rate", (
        "A month's pay is shared equally between the days of that pay month. "
        "If a car joins or leaves partway through a month, the Partner is paid for the days the car was with the Agency."
    )),
    Clause("lease", "How long this agreement lasts", (
        "This agreement lasts for the lease period shown above and ends on its end date. "
        "Both sides are reminded 30 days and 7 days before. "
        "To continue, both sides sign a renewal with a new lease period of 1 to 12 months. "
        "If nobody renews, the cars go back to the Partner after the end date. "
        "A car out on a trip comes back when the trip ends, and every day it earned is paid."
    )),
    Clause("personal_use", "Using a car yourself", (
        "The Partner can ask for a car back for a few days, for personal use or for a service, in their partner account. "
        "The Agency agrees if no trip is booked on those days. "
        "On a daily rate, the car earns nothing on those days and nothing is charged. "
        "On a monthly rate, the car keeps earning its share of the month, and each personal-use day costs "
        "the personal-use price listed above for that car. "
        "If the Agency did not set one, a day costs the monthly rate divided by 30. "
        "The Partner sees the total cost before asking. "
        "The cost is taken from the Partner's pay for each day once it has passed, and shows in their account. "
        "Days away for a service cost nothing. "
        "Time off cancelled before it starts costs nothing. "
        "The personal-use price can only change when both sides agree in writing."
    )),
    Clause("trip_days", "How trip days are counted", (
        "A trip day is a 24-hour block, counted from the moment the trip actually starts. "
        "A block that has started counts as a full day. "
        "If a trip ends early because the car has a fault, the last unfinished day counts "
        "only if 12 hours or more of it had passed."
    )),
    Clause("payouts", "Payouts", (
        "Earnings are paid once a month, on the payday shown above. "
        "In a month that is too short for that day, payment is made on the month's last day. "
        "The Agency pays by M-Pesa, bank transfer or cash, to the details the Partner keeps in their account. "
        "The Partner can see every trip, earning and payout in their partner account at any time."
    )),
    Clause("deductions", "Deductions", (
        "The Agency may deduct money from the Partner's earnings only for a cost this agreement "
        "makes the Partner responsible for, such as a repair the Agency paid for on the Partner's behalf. "
        "Every deduction shows in the Partner's account with its reason. "
        "The Partner may ask for proof and question any deduction. "
        "Mistakes are fixed with a correcting entry. No entry is ever deleted."
    )),
    Clause("costs", "Who pays for what", (
        "The Partner pays for each car's insurance, servicing, tyres and repairs from normal wear. "
        "The Agency pays for cleaning and the day-to-day handling of the cars. "
        "The Partner keeps the insurance valid for hire use and the inspection up to date."
    )),
    Clause("damage", "Damage, accidents and theft", (
        "If a car is damaged, in an accident or stolen during a trip, the Agency tells the Partner as soon as it can. "
        "The Agency claims the cost from the client or the insurer, and handles the claim. "
        "The Partner helps with the insurance claim when asked. "
        "No trip days are earned while a car is off the road."
    )),
    Clause("condition", "Keeping the cars ready", (
        "The Partner hands over each car clean and roadworthy, with a working tracker if the Agency asks for one. "
        "The Agency takes reasonable care of the cars and reports any problem it notices."
    )),
    Clause("taking_back", "Taking a car back", (
        "The Partner may take a car back by giving the Agency 14 days' notice. "
        "A car that is out on a trip is never taken back before the trip ends. "
        "For a short break, the Partner can ask for time off instead (see \"Using a car yourself\")."
    )),
    Clause("agency_decides", "What the Agency decides", (
        "The Agency chooses its clients, sets its prices, and accepts or declines bookings."
    )),
    Clause("privacy", "What the Partner sees, and privacy", (
        "The Partner sees their own cars, trips (dates, number of days and destination), earnings and payouts. "
        "The Partner never sees the Agency's clients' details or what the clients pay. "
        "The Agency keeps the Partner's details (name, contact details, ID number and payout details) "
        "only to run this partnership and pay the Partner, and protects them as the law requires."
    )),
    Clause("ending", "Ending this agreement", (
        "Either side may end this agreement before its end date by giving 30 days' notice in writing. "
        "Cars out on a trip come back when the trip ends. "
        "The Agency pays everything it still owes the Partner on the next payday after the agreement ends."
    )),
    Clause("disagreements", "Disagreements", (
        "If there is a disagreement, both sides first try to settle it by talking. "
        "If that fails within 14 days, either side may take it to mediation or to court."
    )),
    Clause("changes", "Changing this agreement", (
        "This agreement can only be changed in writing, and only when both sides accept the change. "
        "Until then, the signed version stays in force."
    )),
    Clause("signing", "Signing", (
        "By signing, both sides confirm they have read this agreement, understand it and accept it. "
        "A signature made in the partner account or the Agency's dashboard counts the same as one on paper."
    )),
)
DEFAULT_KEYS = {c.key for c in DEFAULT_CLAUSES}


async def template_clauses(db: AsyncSession, tenant_id: int) -> tuple[list[Clause], bool]:
    """The agency's template (hidden clauses included) and whether it is customised."""
    rows = (
        await db.execute(
            select(PartnerContractClause)
            .where(PartnerContractClause.tenant_id == tenant_id)
            .order_by(PartnerContractClause.display_order, PartnerContractClause.id)
        )
    ).scalars().all()
    if not rows:
        return list(DEFAULT_CLAUSES), False
    return [Clause(r.clause_key, r.title, r.content, r.is_active) for r in rows], True


def payday_text(day: int) -> str:
    suffix = "th" if 11 <= day % 100 <= 13 else {1: "st", 2: "nd", 3: "rd"}.get(day % 10, "th")
    text = f"The {day}{suffix} of each month"
    return text + " (or the month's last day when it is shorter)" if day > 28 else text


def _money(value: Decimal) -> str:
    return f"{Decimal(value).quantize(Decimal('0.01'))}"


async def parties(db: AsyncSession, tenant_id: int, partner: Partner) -> dict:
    """The agency and the partner, as printed at the top of every contract document."""
    tenant = (await db.execute(select(Tenant).where(Tenant.id == tenant_id))).scalar_one()
    profile = (
        await db.execute(select(TenantProfile).where(TenantProfile.tenant_id == tenant_id))
    ).scalar_one_or_none()
    return {
        "agency": {
            "name": (profile.company_name if profile and profile.company_name else tenant.name),
            "address": profile.address if profile else None,
            "phone": profile.phone if profile else None,
            "email": profile.email if profile else None,
        },
        "partner": {
            "name": partner.full_name,
            "email": partner.email,
            "phone": partner.phone_number,
            "id_number": partner.id_number,
        },
    }


def money_text(value: Decimal) -> str:
    return _money(value)


def rate_text(rate: Decimal, rate_type: Optional[str]) -> str:
    """'2,500.00 a day' or '45,000.00 a month', for messages."""
    return f"{Decimal(rate):,.2f} a {'month' if rate_type == 'monthly' else 'day'}"


def car_rate_terms(assignment, *, proposed: bool = False) -> dict:
    """A car's money terms as printed in a contract or add-on: rate, rate type and,
    for monthly cars, what a personal-use day costs (agency price, or monthly / 30)."""
    from app.partners.monthly import personal_day_price  # local: keeps this module's imports light

    rate = assignment.proposed_daily_rate if proposed else assignment.daily_rate
    rate_type = (assignment.proposed_rate_type if proposed else assignment.rate_type) or "daily"
    personal = assignment.proposed_personal_rate if proposed else assignment.personal_rate
    terms = {"daily_rate": _money(rate), "rate_type": rate_type, "personal_rate": None}
    if rate_type == "monthly":
        terms["personal_rate"] = _money(personal_day_price(rate, personal))
    return terms


async def build_terms(
    db: AsyncSession,
    *,
    tenant_id: int,
    partner: Partner,
    starts_on: date,
    payout_day: Optional[int],
    assignments: list[tuple],
    lease_months: int,
    ends_on: date,
) -> dict:
    """The full contract as both sides will read it. ``assignments`` are (assignment, vehicle) pairs."""
    clauses, _ = await template_clauses(db, tenant_id)
    return {
        "version": TERMS_VERSION,
        "kind": "contract",
        "title": "Car partnership agreement",
        **await parties(db, tenant_id, partner),
        "starts_on": starts_on.isoformat(),
        "lease_months": lease_months,
        "ends_on": ends_on.isoformat(),
        "payday": payday_text(payout_day or starts_on.day),
        "cars": [
            {
                "plate": vehicle.plate_number,
                "name": car_name(vehicle.make, vehicle.model, vehicle.year),
                **car_rate_terms(assignment),
            }
            for assignment, vehicle in assignments
        ],
        "clauses": [{"title": c.title, "content": c.content} for c in clauses if c.is_active],
    }


def terms_hash(terms: dict) -> str:
    canonical = json.dumps(terms, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()
