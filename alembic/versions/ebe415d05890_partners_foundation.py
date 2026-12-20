"""partners foundation: partner accounts, trips, ledger and strict RLS

Revision ID: ebe415d05890
Revises: 5b7d0a166208
Create Date: 2026-12-20

Partners (vehicle owners, formerly "investors") get their own identity and
data, separate from agency users. This migration is additive: the legacy
investor tables and code are removed in a later cleanup migration.

Isolation model
---------------
A partner session NEVER sets ``app.tenant_id`` or ``app.user_id``. It sets
``app.partner_id`` and ``app.partner_tenant_id`` instead. Every core table's
policy matches on ``app.tenant_id``, so partner sessions are shut out of all
core data (bookings, clients, invoices...) by construction. Partners reach
only what the policies below grant explicitly:

* partner tables: their own rows (money rows read-only);
* vehicles: their own cars in their own agency;
* tenants / tenant_profiles: read their own agency (branding on documents).

Agency writes to partner tables require a logged-in agency user
(``app.user_id`` set), so client-portal and public-link sessions, which carry
only a tenant id, can never write partner data.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "ebe415d05890"
down_revision: Union[str, Sequence[str], None] = "5b7d0a166208"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# ── Policy building blocks ───────────────────────────────────────────────────
PRIVILEGED = "(app_is_system() OR app_is_super_admin())"
AGENCY_USER = (
    "(app_current_user_id() IS NOT NULL"
    " AND NOT app_is_investor()"
    " AND tenant_id = app_current_tenant_id())"
)
_PARTNER_SESSION = "app_current_partner_id() IS NOT NULL"
SELF_PARTNER = (
    f"({_PARTNER_SESSION}"
    " AND id = app_current_partner_id()"
    " AND tenant_id = app_current_partner_tenant_id())"
)
OWNING_PARTNER = (
    f"({_PARTNER_SESSION}"
    " AND partner_id = app_current_partner_id()"
    " AND tenant_id = app_current_partner_tenant_id())"
)
LOGIN_LOOKUP = "(email = app_public_email())"
TOKEN_LOOKUP = "(token_hash = app_public_token_hash())"


def _any(*clauses: str) -> str:
    return " OR ".join(clauses)


# Every partner-module table and who may do what. Tests assert on this dict.
POLICIES = {
    # Accounts: the agency manages its partners; a partner manages only
    # themself; login reads/updates the one row matching the login email.
    "partners": dict(
        read=_any(PRIVILEGED, AGENCY_USER, SELF_PARTNER, LOGIN_LOOKUP),
        insert=_any(PRIVILEGED, AGENCY_USER),
        update=_any(PRIVILEGED, AGENCY_USER, SELF_PARTNER, LOGIN_LOOKUP),
        delete=PRIVILEGED,
    ),
    "partner_refresh_tokens": dict(
        read=_any(PRIVILEGED, OWNING_PARTNER, TOKEN_LOOKUP),
        insert=_any(PRIVILEGED, OWNING_PARTNER),
        update=_any(PRIVILEGED, OWNING_PARTNER, TOKEN_LOOKUP),
        delete=PRIVILEGED,
    ),
    "partner_notifications": dict(
        read=_any(PRIVILEGED, AGENCY_USER, OWNING_PARTNER),
        insert=_any(PRIVILEGED, AGENCY_USER),
        update=_any(PRIVILEGED, OWNING_PARTNER),
        delete=PRIVILEGED,
    ),
    # Trips are written by the core booking hook (agency user or system job).
    "partner_trips": dict(
        read=_any(PRIVILEGED, AGENCY_USER, OWNING_PARTNER),
        insert=_any(PRIVILEGED, AGENCY_USER),
        update=_any(PRIVILEGED, AGENCY_USER),
        delete=PRIVILEGED,
    ),
    # Money is append-only: corrections are new entries, never edits.
    "partner_ledger_entries": dict(
        read=_any(PRIVILEGED, AGENCY_USER, OWNING_PARTNER),
        insert=_any(PRIVILEGED, AGENCY_USER),
        update=PRIVILEGED,
        delete=PRIVILEGED,
    ),
}

# Explicit, additional (permissive) grants on core tables for partner sessions.
PARTNER_VEHICLE = (
    f"({_PARTNER_SESSION}"
    " AND partner_id = app_current_partner_id()"
    " AND tenant_id = app_current_partner_tenant_id())"
)
PARTNER_OWN_AGENCY = f"({_PARTNER_SESSION} AND id = app_current_partner_tenant_id())"
PARTNER_OWN_AGENCY_PROFILE = f"({_PARTNER_SESSION} AND tenant_id = app_current_partner_tenant_id())"
CORE_GRANTS = (
    # (policy name, table, command, USING, WITH CHECK)
    ("partner_vehicles_read", "vehicles", "SELECT", PARTNER_VEHICLE, None),
    ("partner_vehicles_insert", "vehicles", "INSERT", None, PARTNER_VEHICLE),
    ("partner_vehicles_update", "vehicles", "UPDATE", PARTNER_VEHICLE, PARTNER_VEHICLE),
    ("partner_read_own_agency", "tenants", "SELECT", PARTNER_OWN_AGENCY, None),
    ("partner_read_own_agency_profile", "tenant_profiles", "SELECT", PARTNER_OWN_AGENCY_PROFILE, None),
)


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
    op.execute(
        """
        CREATE FUNCTION app_current_partner_id() RETURNS bigint
        LANGUAGE sql STABLE AS $$
            SELECT NULLIF(current_setting('app.partner_id', true), '')::bigint
        $$;

        CREATE FUNCTION app_current_partner_tenant_id() RETURNS bigint
        LANGUAGE sql STABLE AS $$
            SELECT NULLIF(current_setting('app.partner_tenant_id', true), '')::bigint
        $$;
        """
    )

    # ── partners ─────────────────────────────────────────────────────────────
    op.create_table(
        "partners",
        sa.Column("id", sa.Integer(), primary_key=True),
        # One agency per partner for now; a partner_agency_links table replaces
        # this when the marketplace arrives.
        sa.Column("tenant_id", sa.Integer(), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("full_name", sa.String(length=255), nullable=False),
        sa.Column("email", sa.String(length=255), nullable=False),
        sa.Column("phone_number", sa.String(length=30), nullable=True),
        sa.Column("avatar_url", sa.String(length=500), nullable=True),
        sa.Column("password_hash", sa.String(length=255), nullable=True),
        sa.Column("password_changed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("mpesa_phone", sa.String(length=50), nullable=True),
        sa.Column("bank_name", sa.String(length=100), nullable=True),
        sa.Column("bank_account_number", sa.String(length=100), nullable=True),
        sa.Column("bank_account_name", sa.String(length=100), nullable=True),
        sa.Column("id_number", sa.String(length=50), nullable=True),
        sa.Column("id_image_url", sa.String(length=500), nullable=True),
        sa.Column("email_verified", sa.Boolean(), nullable=False, server_default="false"),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default="true"),
        sa.Column("is_suspended", sa.Boolean(), nullable=False, server_default="false"),
        sa.Column("suspension_reason", sa.String(length=500), nullable=True),
        sa.Column("failed_login_attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("account_locked_until", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_login_at", sa.DateTime(timezone=True), nullable=True),
        # Only a hash of the invite token is ever stored.
        sa.Column("invite_token_hash", sa.String(length=128), nullable=True),
        sa.Column("invite_expires_at", sa.DateTime(timezone=True), nullable=True),
        # Only a hash of the password-reset token is ever stored.
        sa.Column("password_reset_token_hash", sa.String(length=128), nullable=True),
        sa.Column("password_reset_expires_at", sa.DateTime(timezone=True), nullable=True),
        *_audit_columns(),
        sa.UniqueConstraint("invite_token_hash", name="uq_partners_invite_token_hash"),
        sa.UniqueConstraint("password_reset_token_hash", name="uq_partners_password_reset_token_hash"),
        sa.CheckConstraint("email = lower(email)", name="ck_partners_email_lowercase"),
        sa.CheckConstraint("failed_login_attempts >= 0", name="ck_partners_failed_logins_non_negative"),
    )
    op.execute("CREATE UNIQUE INDEX uq_partners_email_lower ON partners (lower(email))")
    op.create_index("ix_partners_tenant_id", "partners", ["tenant_id"])
    op.create_index("ix_partners_created_by", "partners", ["created_by"])

    # ── partner_refresh_tokens ───────────────────────────────────────────────
    op.create_table(
        "partner_refresh_tokens",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("tenant_id", sa.Integer(), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("partner_id", sa.Integer(), sa.ForeignKey("partners.id", ondelete="CASCADE"), nullable=False),
        sa.Column("token_hash", sa.String(length=255), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revoked", sa.Boolean(), nullable=False, server_default="false"),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("rotated_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("user_agent", sa.String(length=500), nullable=True),
        sa.Column("ip_address", sa.String(length=45), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint("token_hash", name="uq_partner_refresh_tokens_hash"),
        sa.CheckConstraint("expires_at > created_at", name="ck_partner_refresh_tokens_valid_expiry"),
    )
    op.create_index(
        "ix_partner_refresh_tokens_partner_active",
        "partner_refresh_tokens",
        ["partner_id", "revoked", "expires_at"],
    )

    # ── partner_notifications ────────────────────────────────────────────────
    op.create_table(
        "partner_notifications",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("tenant_id", sa.Integer(), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("partner_id", sa.Integer(), sa.ForeignKey("partners.id", ondelete="CASCADE"), nullable=False),
        sa.Column("type", sa.String(length=50), nullable=False),
        sa.Column("title", sa.String(length=255), nullable=False),
        sa.Column("message", sa.Text(), nullable=False),
        sa.Column("action_url", sa.String(length=500), nullable=True),
        sa.Column("is_read", sa.Boolean(), nullable=False, server_default="false"),
        sa.Column("read_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )
    op.create_index(
        "ix_partner_notifications_partner_unread",
        "partner_notifications",
        ["tenant_id", "partner_id", "is_read", "created_at"],
    )

    # ── vehicles.partner_id ──────────────────────────────────────────────────
    # The legacy vehicles.owner_id (-> users) is dropped in the cleanup migration.
    op.add_column(
        "vehicles",
        sa.Column("partner_id", sa.Integer(), sa.ForeignKey("partners.id", ondelete="RESTRICT"), nullable=True),
    )
    op.create_index("ix_vehicles_tenant_partner", "vehicles", ["tenant_id", "partner_id"])

    # ── partner_trips ────────────────────────────────────────────────────────
    trip_status = postgresql.ENUM(
        "active", "completed", "cancelled", name="partnertripstatus", create_type=False
    )
    trip_status.create(op.get_bind(), checkfirst=True)
    op.create_table(
        "partner_trips",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("tenant_id", sa.Integer(), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("partner_id", sa.Integer(), sa.ForeignKey("partners.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("vehicle_id", sa.Integer(), sa.ForeignKey("vehicles.id", ondelete="SET NULL"), nullable=True),
        sa.Column("booking_id", sa.Integer(), sa.ForeignKey("bookings.id", ondelete="SET NULL"), nullable=True),
        sa.Column("status", trip_status, nullable=False, server_default="active"),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("ended_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("scheduled_return_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("destination", sa.String(length=255), nullable=True),
        sa.Column("rate", sa.Numeric(10, 2), nullable=True),
        sa.Column("rate_type", sa.String(length=20), nullable=True),
        *_audit_columns(),
        sa.UniqueConstraint("tenant_id", "booking_id", name="uq_partner_trips_tenant_booking"),
        sa.CheckConstraint("ended_at IS NULL OR ended_at >= started_at", name="ck_partner_trips_end_after_start"),
        sa.CheckConstraint("(status = 'active') = (ended_at IS NULL)", name="ck_partner_trips_status_matches_end"),
        sa.CheckConstraint("rate IS NULL OR rate >= 0", name="ck_partner_trips_rate_non_negative"),
    )
    op.create_index(
        "ix_partner_trips_tenant_partner_started", "partner_trips", ["tenant_id", "partner_id", "started_at"]
    )
    op.create_index("ix_partner_trips_vehicle_started", "partner_trips", ["vehicle_id", "started_at"])
    op.create_index("ix_partner_trips_created_by", "partner_trips", ["created_by"])
    # At most one running trip per car.
    op.execute(
        "CREATE UNIQUE INDEX uq_partner_trips_one_active_per_vehicle "
        "ON partner_trips (vehicle_id) WHERE status = 'active'"
    )

    # ── partner_ledger_entries ───────────────────────────────────────────────
    entry_type = postgresql.ENUM(
        "earning", "deduction", "payout", name="partnerledgerentrytype", create_type=False
    )
    entry_type.create(op.get_bind(), checkfirst=True)
    op.create_table(
        "partner_ledger_entries",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("tenant_id", sa.Integer(), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
        # RESTRICT everywhere: money history must never disappear as a side effect.
        sa.Column("partner_id", sa.Integer(), sa.ForeignKey("partners.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("vehicle_id", sa.Integer(), sa.ForeignKey("vehicles.id", ondelete="SET NULL"), nullable=True),
        sa.Column("trip_id", sa.Integer(), sa.ForeignKey("partner_trips.id", ondelete="RESTRICT"), nullable=True),
        sa.Column("entry_type", entry_type, nullable=False),
        sa.Column("amount", sa.Numeric(12, 2), nullable=False),
        sa.Column("currency_code", sa.String(length=3), nullable=False, server_default="KES"),
        # For earnings: which 24-hour block of the trip, and its Nairobi date.
        sa.Column("day_index", sa.Integer(), nullable=True),
        sa.Column("period_date", sa.Date(), nullable=True),
        sa.Column("description", sa.Text(), nullable=False),
        *_audit_columns(),
        sa.UniqueConstraint("trip_id", "day_index", name="uq_partner_ledger_trip_day"),
        sa.CheckConstraint("amount > 0", name="ck_partner_ledger_amount_positive"),
        sa.CheckConstraint(
            "entry_type <> 'earning' OR (trip_id IS NOT NULL AND day_index >= 1 AND period_date IS NOT NULL)",
            name="ck_partner_ledger_earning_has_trip_day",
        ),
    )
    op.create_index(
        "ix_partner_ledger_tenant_partner_created",
        "partner_ledger_entries",
        ["tenant_id", "partner_id", "created_at"],
    )
    op.create_index("ix_partner_ledger_vehicle", "partner_ledger_entries", ["vehicle_id", "created_at"])
    op.create_index("ix_partner_ledger_created_by", "partner_ledger_entries", ["created_by"])

    # ── RLS ──────────────────────────────────────────────────────────────────
    for table, rules in POLICIES.items():
        _create_policies(table, **rules)

    for name, table, command, using, check in CORE_GRANTS:
        clauses = []
        if using:
            clauses.append(f"USING ({using})")
        if check:
            clauses.append(f"WITH CHECK ({check})")
        op.execute(f"CREATE POLICY {name} ON {table} FOR {command} {' '.join(clauses)}")


def downgrade() -> None:
    for name, table, *_ in CORE_GRANTS:
        op.execute(f"DROP POLICY IF EXISTS {name} ON {table}")

    op.drop_table("partner_ledger_entries")
    postgresql.ENUM(name="partnerledgerentrytype").drop(op.get_bind(), checkfirst=True)
    op.drop_table("partner_trips")
    postgresql.ENUM(name="partnertripstatus").drop(op.get_bind(), checkfirst=True)
    op.drop_index("ix_vehicles_tenant_partner", table_name="vehicles")
    op.drop_column("vehicles", "partner_id")
    op.drop_table("partner_notifications")
    op.drop_table("partner_refresh_tokens")
    op.drop_table("partners")
    op.execute("DROP FUNCTION IF EXISTS app_current_partner_tenant_id()")
    op.execute("DROP FUNCTION IF EXISTS app_current_partner_id()")
