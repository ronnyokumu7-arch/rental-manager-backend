"""partner agreements, vehicle assignments and payout ledger fields

Revision ID: 3c1f9a7d2b64
Revises: ebe415d05890
Create Date: 2026-12-20

Agency tools for partners (stage 3, step 1):

* ``partner_agreements``: the live partnership. Its start date anchors the
  monthly payout cycle. One active agreement per partner.
* ``partner_vehicle_assignments``: which car belongs to which partner, at
  what daily rate, from when to when. Rate changes close a row and open a new
  one, so history is never overwritten. One open assignment per car.
* ``partner_ledger_entries``: payout method/reference, cycle attribution for
  payouts and deductions, and reversal entries for corrections.

RLS follows the foundation migration: agency users manage their own
agency's rows, partners read only their own, and nobody but the system can
update or delete money rows.

Cross-agency guards: RLS checks a row's own tenant_id, but a plain foreign key
would still let agency A's row point at agency B's partner, car, agreement,
trip or ledger entry (FK checks ignore RLS). Composite foreign keys on
(id, tenant_id) make the database refuse those links outright. Only links
that already RESTRICT deletes are guarded, so delete behaviour is unchanged.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "3c1f9a7d2b64"
down_revision: Union[str, Sequence[str], None] = "ebe415d05890"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# ── Policy building blocks (identical to ebe415d05890) ──────────────────────
PRIVILEGED = "(app_is_system() OR app_is_super_admin())"
AGENCY_USER = (
    "(app_current_user_id() IS NOT NULL"
    " AND NOT app_is_investor()"
    " AND tenant_id = app_current_tenant_id())"
)
OWNING_PARTNER = (
    "(app_current_partner_id() IS NOT NULL"
    " AND partner_id = app_current_partner_id()"
    " AND tenant_id = app_current_partner_tenant_id())"
)


def _any(*clauses: str) -> str:
    return " OR ".join(clauses)


# Both new tables: the agency manages them, the partner may read their own.
POLICIES = {
    "partner_agreements": dict(
        read=_any(PRIVILEGED, AGENCY_USER, OWNING_PARTNER),
        insert=_any(PRIVILEGED, AGENCY_USER),
        update=_any(PRIVILEGED, AGENCY_USER),
        delete=PRIVILEGED,
    ),
    "partner_vehicle_assignments": dict(
        read=_any(PRIVILEGED, AGENCY_USER, OWNING_PARTNER),
        insert=_any(PRIVILEGED, AGENCY_USER),
        update=_any(PRIVILEGED, AGENCY_USER),
        delete=PRIVILEGED,
    ),
}


def _create_policies(table: str, *, read: str, insert: str, update: str, delete: str) -> None:
    op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
    op.execute(f"CREATE POLICY {table}_read ON {table} FOR SELECT USING ({read})")
    op.execute(f"CREATE POLICY {table}_insert ON {table} FOR INSERT WITH CHECK ({insert})")
    op.execute(
        f"CREATE POLICY {table}_update ON {table} FOR UPDATE USING ({update}) WITH CHECK ({update})"
    )
    op.execute(f"CREATE POLICY {table}_delete ON {table} FOR DELETE USING ({delete})")


def _audit_columns() -> list:
    return [
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("created_by", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
    ]


def upgrade() -> None:
    # ── Agreements ──────────────────────────────────────────────────────────
    agreement_status = postgresql.ENUM("active", "ended", name="partneragreementstatus", create_type=False)
    agreement_status.create(op.get_bind(), checkfirst=True)

    op.create_table(
        "partner_agreements",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("tenant_id", sa.Integer(), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("partner_id", sa.Integer(), sa.ForeignKey("partners.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("status", agreement_status, nullable=False, server_default="active"),
        sa.Column("starts_on", sa.Date(), nullable=False),
        sa.Column("ended_on", sa.Date(), nullable=True),
        sa.Column("payout_day", sa.Integer(), nullable=True),
        sa.Column("document_url", sa.String(length=500), nullable=True),
        sa.Column("notes", sa.Text(), nullable=True),
        sa.Column("end_reason", sa.String(length=500), nullable=True),
        sa.Column("activated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("ended_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("ended_by", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        *_audit_columns(),
        sa.CheckConstraint("ended_on IS NULL OR ended_on >= starts_on", name="ck_partner_agreements_end_after_start"),
        sa.CheckConstraint("(status = 'ended') = (ended_on IS NOT NULL)", name="ck_partner_agreements_status_matches_end"),
        sa.CheckConstraint("payout_day IS NULL OR payout_day BETWEEN 1 AND 31", name="ck_partner_agreements_payout_day"),
    )
    op.create_index("ix_partner_agreements_tenant_partner", "partner_agreements", ["tenant_id", "partner_id"])
    op.create_index(
        "uq_partner_agreements_one_active",
        "partner_agreements",
        ["partner_id"],
        unique=True,
        postgresql_where=sa.text("status = 'active'"),
    )

    # ── Vehicle assignments ─────────────────────────────────────────────────
    op.create_table(
        "partner_vehicle_assignments",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("tenant_id", sa.Integer(), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("partner_id", sa.Integer(), sa.ForeignKey("partners.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("vehicle_id", sa.Integer(), sa.ForeignKey("vehicles.id", ondelete="RESTRICT"), nullable=False),
        sa.Column(
            "agreement_id", sa.Integer(), sa.ForeignKey("partner_agreements.id", ondelete="RESTRICT"), nullable=False
        ),
        sa.Column("daily_rate", sa.Numeric(10, 2), nullable=False),
        sa.Column("assigned_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("unassigned_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("unassigned_by", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        *_audit_columns(),
        sa.CheckConstraint("daily_rate > 0", name="ck_partner_assignments_rate_positive"),
        sa.CheckConstraint(
            "unassigned_at IS NULL OR unassigned_at >= assigned_at", name="ck_partner_assignments_end_after_start"
        ),
    )
    op.create_index(
        "ix_partner_assignments_tenant_partner", "partner_vehicle_assignments", ["tenant_id", "partner_id"]
    )
    op.create_index(
        "uq_partner_assignments_one_open_per_vehicle",
        "partner_vehicle_assignments",
        ["vehicle_id"],
        unique=True,
        postgresql_where=sa.text("unassigned_at IS NULL"),
    )

    for table, rules in POLICIES.items():
        _create_policies(table, **rules)

    # ── Ledger: payout details, cycle attribution, reversals ────────────────
    op.add_column("partner_ledger_entries", sa.Column("payout_method", sa.String(length=20), nullable=True))
    op.add_column("partner_ledger_entries", sa.Column("payout_reference", sa.String(length=100), nullable=True))
    op.add_column(
        "partner_ledger_entries",
        sa.Column(
            "reverses_entry_id",
            sa.Integer(),
            sa.ForeignKey("partner_ledger_entries.id", ondelete="RESTRICT"),
            nullable=True,
        ),
    )
    op.create_unique_constraint("uq_partner_ledger_reverses_once", "partner_ledger_entries", ["reverses_entry_id"])

    # A reversal of an earning carries no trip/day of its own (the original keeps
    # its unique trip+day slot), so the earning check gains a reversal exemption.
    op.drop_constraint("ck_partner_ledger_earning_has_trip_day", "partner_ledger_entries", type_="check")
    op.create_check_constraint(
        "ck_partner_ledger_earning_has_trip_day",
        "partner_ledger_entries",
        "entry_type <> 'earning' OR reverses_entry_id IS NOT NULL"
        " OR (trip_id IS NOT NULL AND day_index >= 1 AND period_date IS NOT NULL)",
    )
    op.create_check_constraint(
        "ck_partner_ledger_cycle_required", "partner_ledger_entries", "entry_type = 'earning' OR period_date IS NOT NULL"
    )
    op.create_check_constraint(
        "ck_partner_ledger_reversal_has_no_trip_day",
        "partner_ledger_entries",
        "reverses_entry_id IS NULL OR (trip_id IS NULL AND day_index IS NULL)",
    )
    op.create_check_constraint(
        "ck_partner_ledger_payout_fields_on_payouts",
        "partner_ledger_entries",
        "(payout_method IS NULL AND payout_reference IS NULL) OR entry_type = 'payout'",
    )
    op.create_check_constraint(
        "ck_partner_ledger_payout_method",
        "partner_ledger_entries",
        "payout_method IS NULL OR payout_method IN ('mpesa', 'bank', 'cash', 'other')",
    )
    op.create_index(
        "ix_partner_ledger_partner_period", "partner_ledger_entries", ["tenant_id", "partner_id", "period_date"]
    )

    # ── Cross-agency guards (see module docstring) ──────────────────────────
    _create_tenant_guards()


# Keys the guards point at: (table, columns, name). ids are already unique, so these cannot fail.
GUARD_KEYS = (
    ("partners", ("id", "tenant_id"), "uq_partners_id_tenant"),
    ("vehicles", ("id", "tenant_id"), "uq_vehicles_id_tenant"),
    ("partner_agreements", ("id", "partner_id", "tenant_id"), "uq_partner_agreements_id_partner_tenant"),
    ("partner_trips", ("id", "partner_id", "tenant_id"), "uq_partner_trips_id_partner_tenant"),
    ("partner_ledger_entries", ("id", "partner_id", "tenant_id"), "uq_partner_ledger_id_partner_tenant"),
)
# Links that must stay inside one agency (and one partner): (table, columns, ref table, ref columns, name).
GUARD_LINKS = (
    ("vehicles", ("partner_id", "tenant_id"), "partners", ("id", "tenant_id"), "fk_vehicles_partner_same_agency"),
    ("partner_notifications", ("partner_id", "tenant_id"), "partners", ("id", "tenant_id"),
     "fk_partner_notifications_partner_same_agency"),
    ("partner_trips", ("partner_id", "tenant_id"), "partners", ("id", "tenant_id"), "fk_partner_trips_partner_same_agency"),
    ("partner_agreements", ("partner_id", "tenant_id"), "partners", ("id", "tenant_id"),
     "fk_partner_agreements_partner_same_agency"),
    ("partner_vehicle_assignments", ("vehicle_id", "tenant_id"), "vehicles", ("id", "tenant_id"),
     "fk_partner_assignments_vehicle_same_agency"),
    ("partner_vehicle_assignments", ("agreement_id", "partner_id", "tenant_id"), "partner_agreements",
     ("id", "partner_id", "tenant_id"), "fk_partner_assignments_agreement_same_partner"),
    ("partner_ledger_entries", ("partner_id", "tenant_id"), "partners", ("id", "tenant_id"),
     "fk_partner_ledger_partner_same_agency"),
    ("partner_ledger_entries", ("trip_id", "partner_id", "tenant_id"), "partner_trips",
     ("id", "partner_id", "tenant_id"), "fk_partner_ledger_trip_same_partner"),
    ("partner_ledger_entries", ("reverses_entry_id", "partner_id", "tenant_id"), "partner_ledger_entries",
     ("id", "partner_id", "tenant_id"), "fk_partner_ledger_reversal_same_partner"),
)


def _create_tenant_guards() -> None:
    for table, columns, name in GUARD_KEYS:
        op.create_unique_constraint(name, table, list(columns))
    for table, columns, ref_table, ref_columns, name in GUARD_LINKS:
        op.create_foreign_key(name, table, ref_table, list(columns), list(ref_columns), ondelete="RESTRICT")


def _drop_tenant_guards() -> None:
    for table, _columns, _ref_table, _ref_columns, name in reversed(GUARD_LINKS):
        op.drop_constraint(name, table, type_="foreignkey")
    for table, _columns, name in reversed(GUARD_KEYS):
        op.drop_constraint(name, table, type_="unique")


def downgrade() -> None:
    _drop_tenant_guards()
    op.drop_index("ix_partner_ledger_partner_period", table_name="partner_ledger_entries")
    for name in (
        "ck_partner_ledger_payout_method",
        "ck_partner_ledger_payout_fields_on_payouts",
        "ck_partner_ledger_reversal_has_no_trip_day",
        "ck_partner_ledger_cycle_required",
    ):
        op.drop_constraint(name, "partner_ledger_entries", type_="check")
    # Reversal rows can't satisfy the original earning check; remove them first.
    # FORCE RLS applies to this session too, so act as the system for this
    # transaction only (delete is PRIVILEGED-only).
    op.execute("SELECT set_config('app.is_system', 'true', true)")
    op.execute("DELETE FROM partner_ledger_entries WHERE reverses_entry_id IS NOT NULL")
    op.drop_constraint("ck_partner_ledger_earning_has_trip_day", "partner_ledger_entries", type_="check")
    op.create_check_constraint(
        "ck_partner_ledger_earning_has_trip_day",
        "partner_ledger_entries",
        "entry_type <> 'earning' OR (trip_id IS NOT NULL AND day_index >= 1 AND period_date IS NOT NULL)",
    )
    op.drop_constraint("uq_partner_ledger_reverses_once", "partner_ledger_entries", type_="unique")
    op.drop_column("partner_ledger_entries", "reverses_entry_id")
    op.drop_column("partner_ledger_entries", "payout_reference")
    op.drop_column("partner_ledger_entries", "payout_method")

    op.drop_table("partner_vehicle_assignments")
    op.drop_table("partner_agreements")
    postgresql.ENUM(name="partneragreementstatus").drop(op.get_bind(), checkfirst=True)
