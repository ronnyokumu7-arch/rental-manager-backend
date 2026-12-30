"""Contracts keep the clause wording they were signed with.

Adds contracts.signed_clauses and contract_versions.signed_clauses (JSON, empty),
then saves, on every contract already signed and every kept older version, the
wording in force today: Rental Garage's default clauses as they read in this
release (copied below, fixed: later changes to the defaults never reach here)
merged with the agency's own active Business Policies, exactly as
app/services/business_policy.get_effective_policy_document does. Marked
{"from": "release"}: the best record there is for contracts signed before this.
See app/services/contract_clauses.py.

Revision ID: a8c4e6f0b2d5
Revises: f1c3e5a7b9d2
Create Date: 2026-12-30
"""
import json
from datetime import datetime, timezone

import sqlalchemy as sa
from alembic import op

revision = "a8c4e6f0b2d5"
down_revision = "f1c3e5a7b9d2"
branch_labels = None
depends_on = None

# Rental Garage's default clauses as they read on 2026-12-30 (business_policy.default_document()).
DEFAULTS = json.loads(r"""
{
    "agency_policies": [
        {
            "category": "agency_policies",
            "clause_key": "rental_terms",
            "title": "General Rental Terms",
            "content": "The renter must be at least 18 years of age and hold a valid driver's licence. The vehicle must be used only for lawful purposes and within the agreed rental period. Sub-letting or use of the vehicle by unauthorised drivers is strictly prohibited.",
            "display_order": 1,
            "is_custom": false,
            "policy_id": null
        },
        {
            "category": "agency_policies",
            "clause_key": "fuel_policy",
            "title": "Fuel Policy",
            "content": "The vehicle is provided with a full tank of fuel and must be returned with a full tank. Any fuel deficit at the time of return will be charged to the renter at the current market rate plus a refuelling service fee.",
            "display_order": 2,
            "is_custom": false,
            "policy_id": null
        },
        {
            "category": "agency_policies",
            "clause_key": "damage_policy",
            "title": "Damage Policy",
            "content": "The renter is liable for all damage, loss, or theft occurring during the rental period. Pre-existing damage will be noted on the vehicle condition report at the time of pickup. The renter must report any new damage immediately and before returning the vehicle.",
            "display_order": 3,
            "is_custom": false,
            "policy_id": null
        },
        {
            "category": "agency_policies",
            "clause_key": "insurance_excess",
            "title": "Insurance Excess",
            "content": "This car is insured by {insurer} under {cover}. If it is damaged, stolen or in an accident during the rental, you pay the excess of {excess} for each incident, and the insurance covers the rest. Where the insurance does not pay (for example an unapproved driver, driving under the influence, or use against these terms), you pay the full cost.",
            "display_order": 4,
            "is_custom": false,
            "policy_id": null
        },
        {
            "category": "agency_policies",
            "clause_key": "late_return",
            "title": "Late Return Policy",
            "content": "The vehicle must be returned by the agreed date and time. Returns after the agreed time will be charged at the daily rate pro-rated per hour. Please contact us in advance if you require an extension.",
            "display_order": 5,
            "is_custom": false,
            "policy_id": null
        },
        {
            "category": "agency_policies",
            "clause_key": "deposit",
            "title": "Security Deposit",
            "content": "A refundable security deposit of {deposit} is paid with the booking. It is given back when the car is returned, less any extra charges such as fuel, damage, tolls or fines.",
            "display_order": 6,
            "is_custom": false,
            "policy_id": null
        },
        {
            "category": "agency_policies",
            "clause_key": "cancellation",
            "title": "Cancellation Policy",
            "content": "Cancellations made more than 24 hours before the rental start time are eligible for a full refund. Cancellations within 24 hours of the rental start time will incur a charge equivalent to one day's rental. No-shows will be charged the full booking amount.",
            "display_order": 7,
            "is_custom": false,
            "policy_id": null
        }
    ],
    "statutory_declaration": [
        {
            "category": "statutory_declaration",
            "clause_key": "lawful_use",
            "title": "Lawful Use",
            "content": "I will use this vehicle strictly for legal purposes.",
            "display_order": 1,
            "is_custom": false,
            "policy_id": null
        },
        {
            "category": "statutory_declaration",
            "clause_key": "age_range",
            "title": "Age Range",
            "content": "I am between 23 and 70 years old.",
            "display_order": 2,
            "is_custom": false,
            "policy_id": null
        },
        {
            "category": "statutory_declaration",
            "clause_key": "fitness",
            "title": "Physical Fitness",
            "content": "I am physically fit to drive safely (no vision, hearing, or medical conditions that affect driving).",
            "display_order": 3,
            "is_custom": false,
            "policy_id": null
        },
        {
            "category": "statutory_declaration",
            "clause_key": "convictions",
            "title": "Driving Record",
            "content": "I have not been convicted of careless, reckless, or dangerous driving in the last 5 years.",
            "display_order": 4,
            "is_custom": false,
            "policy_id": null
        },
        {
            "category": "statutory_declaration",
            "clause_key": "licence_years",
            "title": "Licence Experience",
            "content": "I have held a valid driver's license for at least 2 years.",
            "display_order": 5,
            "is_custom": false,
            "policy_id": null
        },
        {
            "category": "statutory_declaration",
            "clause_key": "insurance_history",
            "title": "Insurance History",
            "content": "No insurance company has ever refused my application, demanded higher premiums, or cancelled my policy.",
            "display_order": 6,
            "is_custom": false,
            "policy_id": null
        }
    ],
    "general_conditions": [
        {
            "category": "general_conditions",
            "clause_key": "use_restrictions",
            "title": "Use Restrictions",
            "content": "Only you or pre-approved drivers may operate this vehicle. Do not use it for paid transport, towing, racing, illegal activities, or while under the influence of alcohol/drugs. Keep the vehicle locked and all documents with you. Subleasing or transferring this contract is prohibited.",
            "display_order": 1,
            "is_custom": false,
            "policy_id": null
        },
        {
            "category": "general_conditions",
            "clause_key": "vehicle_condition",
            "title": "Vehicle Condition",
            "content": "You received the vehicle in good condition. Replace any damaged tires (not normal wear) at your expense. Do not tamper with the trip recorder or GPS. If the recorder fails, you will be charged for 500 KM per day until resolved.",
            "display_order": 2,
            "is_custom": false,
            "policy_id": null
        },
        {
            "category": "general_conditions",
            "clause_key": "extensions",
            "title": "Extensions",
            "content": "Want to keep the car longer? Get written approval first and pay the extension fee immediately. Late returns without approval may be treated as unauthorized use or misappropriation.",
            "display_order": 3,
            "is_custom": false,
            "policy_id": null
        },
        {
            "category": "general_conditions",
            "clause_key": "payments",
            "title": "Payments",
            "content": "You are responsible for all charges, traffic fines, parking tickets, and tolls. Payments must be made within 48 hours of request. Late payments incur 2% monthly interest.",
            "display_order": 4,
            "is_custom": false,
            "policy_id": null
        },
        {
            "category": "general_conditions",
            "clause_key": "insurance_accidents",
            "title": "Insurance & Accidents",
            "content": "Report any accident, theft, or damage to us within 24 hours. Report to police immediately if there is injury or theft, and attach the police report. Do not admit fault or settle with third parties without our written consent. Insurance only covers the agreed rental period.",
            "display_order": 5,
            "is_custom": false,
            "policy_id": null
        },
        {
            "category": "general_conditions",
            "clause_key": "maintenance_repairs",
            "title": "Maintenance & Repairs",
            "content": "Normal wear is our responsibility. For breakdowns or repairs, get written approval from us first. Keep all receipts and return replaced parts for inspection.",
            "display_order": 6,
            "is_custom": false,
            "policy_id": null
        },
        {
            "category": "general_conditions",
            "clause_key": "fuel_oil",
            "title": "Fuel & Oil",
            "content": "You pay for fuel. Regularly check oil, water, and gearbox levels. Keep fuel receipts if reimbursement is required per company policy.",
            "display_order": 7,
            "is_custom": false,
            "policy_id": null
        },
        {
            "category": "general_conditions",
            "clause_key": "liability",
            "title": "Liability",
            "content": "You and approved drivers are fully responsible for traffic violations, fines, and damages caused during the rental period.",
            "display_order": 8,
            "is_custom": false,
            "policy_id": null
        },
        {
            "category": "general_conditions",
            "clause_key": "contract_validity",
            "title": "Contract Validity",
            "content": "This document contains the full agreement. Only written amendments signed by both parties are valid.",
            "display_order": 9,
            "is_custom": false,
            "policy_id": null
        },
        {
            "category": "general_conditions",
            "clause_key": "disputes",
            "title": "Disputes",
            "content": "Any disagreements will be resolved exclusively by the Courts of Kenya.",
            "display_order": 10,
            "is_custom": false,
            "policy_id": null
        },
        {
            "category": "general_conditions",
            "clause_key": "vehicle_replacement",
            "title": "Vehicle Replacement",
            "content": "We reserve the right to replace your vehicle with a similar model if needed (e.g., mechanical issues, prior hirer delays, or operational requirements).",
            "display_order": 11,
            "is_custom": false,
            "policy_id": null
        },
        {
            "category": "general_conditions",
            "clause_key": "data_sharing",
            "title": "Data Sharing",
            "content": "We collect your information to manage this rental per Kenya's Data Protection Act. Anonymized data may be used to improve our platform and services.",
            "display_order": 12,
            "is_custom": false,
            "policy_id": null
        }
    ]
}""")


def _document(rows: list) -> dict:
    """The same merge as business_policy.get_effective_policy_document, on these rows."""
    overrides, customs = {}, {}
    for r in rows:
        if r["clause_key"]:
            overrides[(r["category"], r["clause_key"])] = r
        else:
            customs.setdefault(r["category"], []).append(r)
    document = {}
    for cat, clauses in DEFAULTS.items():
        merged = []
        for d in clauses:
            o = overrides.get((cat, d["clause_key"]))
            if o:
                merged.append({
                    "category": cat, "clause_key": d["clause_key"], "title": o["title"],
                    "content": o["content"], "display_order": d["display_order"],
                    "is_custom": True, "policy_id": o["id"],
                })
            else:
                merged.append(dict(d))
        for r in customs.get(cat, []):
            merged.append({
                "category": cat, "clause_key": None, "title": r["title"], "content": r["content"],
                "display_order": r["display_order"], "is_custom": True, "policy_id": r["id"],
            })
        document[cat] = merged
    return document


def upgrade() -> None:
    op.add_column("contracts", sa.Column("signed_clauses", sa.JSON(), nullable=True))
    op.add_column("contract_versions", sa.Column("signed_clauses", sa.JSON(), nullable=True))

    # FORCE RLS applies to this session too: act as the system for this transaction only.
    bind = op.get_bind()
    bind.execute(sa.text("SELECT set_config('app.is_system', 'true', true)"))
    signed = bind.execute(sa.text(
        "SELECT id, tenant_id FROM contracts "
        "WHERE signed_clauses IS NULL AND (signed_by_client IS TRUE OR status::text = 'signed')"
    )).mappings().all()
    kept = bind.execute(sa.text(
        "SELECT id, tenant_id FROM contract_versions WHERE signed_clauses IS NULL"
    )).mappings().all()
    tenants = {r["tenant_id"] for r in [*signed, *kept]}
    if not tenants:
        return
    policies = bind.execute(sa.text(
        "SELECT id, tenant_id, category, clause_key, title, content, display_order "
        "FROM tenant_policies WHERE is_active IS TRUE AND tenant_id = ANY(:t) "
        "ORDER BY category, display_order, id"
    ), {"t": list(tenants)}).mappings().all()
    at = datetime.now(timezone.utc).isoformat()
    records = {}
    for tenant in tenants:
        rows = [dict(p) for p in policies if p["tenant_id"] == tenant]
        records[tenant] = json.dumps({"from": "release", "at": at, "document": _document(rows)})
    for table, items in (("contracts", signed), ("contract_versions", kept)):
        for r in items:
            bind.execute(
                sa.text(f"UPDATE {table} SET signed_clauses = CAST(:rec AS json) WHERE id = :id"),
                {"rec": records[r["tenant_id"]], "id": r["id"]},
            )


def downgrade() -> None:
    op.drop_column("contract_versions", "signed_clauses")
    op.drop_column("contracts", "signed_clauses")
