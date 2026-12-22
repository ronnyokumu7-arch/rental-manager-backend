"""Lease periods and monthly rates.

partner_vehicle_assignments:
- ``rate_type``: 'daily' (earns per trip day, as before) or 'monthly' (a fixed
  monthly amount, paid by days the car is with the agency, whether it worked or
  not). ``daily_rate`` keeps holding the amount, per day or per month.
- ``proposed_rate_type`` travels with ``proposed_daily_rate`` (both set or both empty).
- ``earns_from``: the first day a monthly car can earn (the day it joined a
  signed partnership). Daily cars earn per trip and ignore it.
- ``personal_rate``: monthly cars only, what each approved personal-use day
  costs the partner (deducted from their pay). Empty = monthly amount / 30.
  ``proposed_personal_rate`` travels with a proposed rate.

partner_agreements:
- ``lease_ends_on``: the last day of the lease. Empty = open-ended (partnerships
  that went live before leases existed). Renewal add-ons move it.
- ``lease_reminded``: the last reminder sent (30 or 7 days before), so each is sent once.

partner_contracts: ``lease_months`` and ``ends_on`` for contracts and renewal add-ons.

partner_ledger_entries: monthly earnings and personal-use charges are one row
per car per day per type, keyed by ``assignment_id`` + ``period_date`` +
``entry_type`` (the database refuses a second copy).

partner_car_submissions: ``rate_type``, how the partner wants to be paid for the car.

Revision ID: b8e2d4f6a1c3
Revises: a3c7e9b1d540
"""
import sqlalchemy as sa
from alembic import op

revision = "b8e2d4f6a1c3"
down_revision = "a3c7e9b1d540"
branch_labels = None
depends_on = None

RATE_TYPES = "('daily', 'monthly')"


def upgrade() -> None:
    # Data checks and fixes below must see every row, not just one agency's (RLS).
    op.execute("SELECT set_config('app.is_system', 'true', true)")
    # ── assignments ──────────────────────────────────────────────────────────
    op.add_column(
        "partner_vehicle_assignments",
        sa.Column("rate_type", sa.String(10), nullable=False, server_default="daily"),
    )
    op.add_column("partner_vehicle_assignments", sa.Column("proposed_rate_type", sa.String(10), nullable=True))
    op.add_column("partner_vehicle_assignments", sa.Column("earns_from", sa.Date(), nullable=True))
    op.add_column("partner_vehicle_assignments", sa.Column("personal_rate", sa.Numeric(10, 2), nullable=True))
    op.add_column(
        "partner_vehicle_assignments", sa.Column("proposed_personal_rate", sa.Numeric(10, 2), nullable=True)
    )
    op.create_check_constraint(
        "ck_partner_assignments_personal_rate",
        "partner_vehicle_assignments",
        "(personal_rate IS NULL OR (personal_rate > 0 AND rate_type = 'monthly'))"
        " AND (proposed_personal_rate IS NULL OR (proposed_personal_rate > 0 AND proposed_rate_type = 'monthly'))",
    )
    op.create_check_constraint(
        "ck_partner_assignments_rate_type", "partner_vehicle_assignments", f"rate_type IN {RATE_TYPES}"
    )
    # Rates already proposed (before monthly rates existed) are daily rates.
    op.execute(
        "UPDATE partner_vehicle_assignments SET proposed_rate_type = rate_type WHERE proposed_daily_rate IS NOT NULL"
    )
    op.create_check_constraint(
        "ck_partner_assignments_proposed_rate_type",
        "partner_vehicle_assignments",
        f"(proposed_rate_type IS NULL) = (proposed_daily_rate IS NULL) "
        f"AND (proposed_rate_type IS NULL OR proposed_rate_type IN {RATE_TYPES})",
    )
    # Existing linked cars: they could have earned from when they joined a running partnership.
    op.execute(
        """
        UPDATE partner_vehicle_assignments a
        SET earns_from = GREATEST((a.assigned_at AT TIME ZONE 'Africa/Nairobi')::date, g.starts_on)
        FROM partner_agreements g
        WHERE g.id = a.agreement_id
        """
    )
    op.create_unique_constraint(
        "uq_partner_assignments_id_partner_tenant", "partner_vehicle_assignments", ["id", "partner_id", "tenant_id"]
    )

    # ── agreements ───────────────────────────────────────────────────────────
    op.add_column("partner_agreements", sa.Column("lease_ends_on", sa.Date(), nullable=True))
    op.add_column("partner_agreements", sa.Column("lease_reminded", sa.SmallInteger(), nullable=True))
    op.create_check_constraint(
        "ck_partner_agreements_lease_after_start",
        "partner_agreements",
        "lease_ends_on IS NULL OR lease_ends_on >= starts_on",
    )
    op.create_check_constraint(
        "ck_partner_agreements_lease_reminded",
        "partner_agreements",
        "lease_reminded IS NULL OR lease_reminded IN (30, 7)",
    )

    # ── contracts ────────────────────────────────────────────────────────────
    op.add_column("partner_contracts", sa.Column("lease_months", sa.SmallInteger(), nullable=True))
    op.add_column("partner_contracts", sa.Column("ends_on", sa.Date(), nullable=True))
    op.create_check_constraint(
        "ck_partner_contracts_lease",
        "partner_contracts",
        "(lease_months IS NULL) = (ends_on IS NULL)"
        " AND (lease_months IS NULL OR (lease_months BETWEEN 1 AND 12 AND kind <> 'notice'))",
    )

    # ── ledger: monthly earnings ─────────────────────────────────────────────
    op.add_column("partner_ledger_entries", sa.Column("assignment_id", sa.Integer(), nullable=True))
    op.create_foreign_key(
        "fk_partner_ledger_assignment_same_partner",
        "partner_ledger_entries",
        "partner_vehicle_assignments",
        ["assignment_id", "partner_id", "tenant_id"],
        ["id", "partner_id", "tenant_id"],
        ondelete="RESTRICT",
    )
    op.drop_constraint("ck_partner_ledger_earning_has_trip_day", "partner_ledger_entries", type_="check")
    op.create_check_constraint(
        "ck_partner_ledger_earning_has_trip_day",
        "partner_ledger_entries",
        "entry_type <> 'earning' OR reverses_entry_id IS NOT NULL"
        " OR (trip_id IS NOT NULL AND day_index >= 1 AND period_date IS NOT NULL AND assignment_id IS NULL)"
        " OR (assignment_id IS NOT NULL AND period_date IS NOT NULL AND trip_id IS NULL AND day_index IS NULL)",
    )
    op.create_check_constraint(
        "ck_partner_ledger_assignment_on_earnings",
        "partner_ledger_entries",
        "assignment_id IS NULL OR (entry_type IN ('earning', 'deduction') AND reverses_entry_id IS NULL"
        " AND period_date IS NOT NULL)",
    )
    op.create_index(
        "uq_partner_ledger_assignment_day",
        "partner_ledger_entries",
        ["assignment_id", "period_date", "entry_type"],
        unique=True,
        postgresql_where=sa.text("assignment_id IS NOT NULL"),
    )

    # ── car offers ───────────────────────────────────────────────────────────
    op.add_column("partner_car_submissions", sa.Column("rate_type", sa.String(10), nullable=True))
    op.create_check_constraint(
        "ck_partner_car_submissions_rate_type",
        "partner_car_submissions",
        f"rate_type IS NULL OR rate_type IN {RATE_TYPES}",
    )


def downgrade() -> None:
    # Data checks and fixes below must see every row, not just one agency's (RLS).
    op.execute("SELECT set_config('app.is_system', 'true', true)")
    # Fails on purpose while monthly money or leases exist: they must not be lost.
    op.execute(
        "DO $$ BEGIN IF EXISTS (SELECT 1 FROM partner_ledger_entries WHERE assignment_id IS NOT NULL)"
        " OR EXISTS (SELECT 1 FROM partner_vehicle_assignments WHERE rate_type <> 'daily' OR proposed_rate_type <> 'daily')"
        " OR EXISTS (SELECT 1 FROM partner_agreements WHERE lease_ends_on IS NOT NULL) THEN "
        "RAISE EXCEPTION 'Monthly rates or lease periods exist; refusing to drop them'; END IF; END $$"
    )
    op.drop_constraint("ck_partner_car_submissions_rate_type", "partner_car_submissions", type_="check")
    op.drop_column("partner_car_submissions", "rate_type")

    op.drop_index("uq_partner_ledger_assignment_day", table_name="partner_ledger_entries")
    op.drop_constraint("ck_partner_ledger_assignment_on_earnings", "partner_ledger_entries", type_="check")
    op.drop_constraint("ck_partner_ledger_earning_has_trip_day", "partner_ledger_entries", type_="check")
    op.create_check_constraint(
        "ck_partner_ledger_earning_has_trip_day",
        "partner_ledger_entries",
        "entry_type <> 'earning' OR reverses_entry_id IS NOT NULL"
        " OR (trip_id IS NOT NULL AND day_index >= 1 AND period_date IS NOT NULL)",
    )
    op.drop_constraint("fk_partner_ledger_assignment_same_partner", "partner_ledger_entries", type_="foreignkey")
    op.drop_column("partner_ledger_entries", "assignment_id")

    op.drop_constraint("ck_partner_contracts_lease", "partner_contracts", type_="check")
    op.drop_column("partner_contracts", "ends_on")
    op.drop_column("partner_contracts", "lease_months")

    op.drop_constraint("ck_partner_agreements_lease_reminded", "partner_agreements", type_="check")
    op.drop_constraint("ck_partner_agreements_lease_after_start", "partner_agreements", type_="check")
    op.drop_column("partner_agreements", "lease_reminded")
    op.drop_column("partner_agreements", "lease_ends_on")

    op.drop_constraint("uq_partner_assignments_id_partner_tenant", "partner_vehicle_assignments", type_="unique")
    op.drop_constraint("ck_partner_assignments_personal_rate", "partner_vehicle_assignments", type_="check")
    op.drop_column("partner_vehicle_assignments", "proposed_personal_rate")
    op.drop_column("partner_vehicle_assignments", "personal_rate")
    op.drop_constraint("ck_partner_assignments_proposed_rate_type", "partner_vehicle_assignments", type_="check")
    op.drop_constraint("ck_partner_assignments_rate_type", "partner_vehicle_assignments", type_="check")
    op.drop_column("partner_vehicle_assignments", "earns_from")
    op.drop_column("partner_vehicle_assignments", "proposed_rate_type")
    op.drop_column("partner_vehicle_assignments", "rate_type")
