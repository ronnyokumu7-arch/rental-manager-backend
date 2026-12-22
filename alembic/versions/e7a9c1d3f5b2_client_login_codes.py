"""One-time email codes and remembered devices for the client portal.

client_login_codes:
- purpose 'login' and 'login_failure': tenant_id NULL; readable and writable by
  the system context only (the shared login page looks across agencies as system).
- purpose 'email_change': tenant_id set; the logged-in client's own agency
  context may read and write its rows.
client_trusted_devices: system context only.
Codes, login passes and device tokens are stored as keyed hashes only.

Additive only: two new tables. No existing rows change.

Revision ID: e7a9c1d3f5b2
Revises: f1b3d5a7c9e2
"""
import sqlalchemy as sa
from alembic import op

revision = "e7a9c1d3f5b2"
down_revision = "f1b3d5a7c9e2"
branch_labels = None
depends_on = None

TABLE = "client_login_codes"
ACCESS = "(app_is_system() OR (tenant_id IS NOT NULL AND tenant_id = app_current_tenant_id()))"
DEVICES = "client_trusted_devices"
DEVICES_ACCESS = "(app_is_system())"


def _lock_down(table: str, policy: str, access: str) -> None:
    op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
    op.execute(f"CREATE POLICY {policy} ON {table} USING {access} WITH CHECK {access}")


def upgrade() -> None:
    op.create_table(
        TABLE,
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("purpose", sa.String(length=20), nullable=False),
        sa.Column("challenge_id", sa.String(length=64), nullable=False),
        sa.Column("client_ids", sa.JSON(), nullable=True),
        sa.Column("tenant_id", sa.Integer(), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=True),
        sa.Column("client_id", sa.Integer(), sa.ForeignKey("clients.id", ondelete="CASCADE"), nullable=True),
        sa.Column("email", sa.String(length=255), nullable=False),
        sa.Column("code_hash", sa.String(length=64), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("consumed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("ticket_hash", sa.String(length=64), nullable=True, unique=True),
        sa.Column("ticket_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint(
            "purpose IN ('login', 'login_failure', 'email_change')", name="ck_client_login_codes_purpose"
        ),
        sa.CheckConstraint(
            "(purpose IN ('login', 'login_failure') AND tenant_id IS NULL AND client_id IS NULL)"
            " OR (purpose = 'email_change' AND tenant_id IS NOT NULL AND client_id IS NOT NULL)",
            name="ck_client_login_codes_scope",
        ),
    )
    op.create_index("ix_client_login_codes_challenge_id", TABLE, ["challenge_id"])
    op.create_index("ix_client_login_codes_email", TABLE, ["email"])
    op.create_index("ix_client_login_codes_created", TABLE, ["created_at"])
    _lock_down(TABLE, "client_login_codes_access", ACCESS)

    op.create_table(
        DEVICES,
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("token_hash", sa.String(length=64), nullable=False, unique=True),
        sa.Column("email", sa.String(length=255), nullable=False),
        sa.Column("account_marker", sa.String(length=64), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_used_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index("ix_client_trusted_devices_email", DEVICES, ["email"])
    _lock_down(DEVICES, "client_trusted_devices_access", DEVICES_ACCESS)


def downgrade() -> None:
    op.execute(f"DROP POLICY IF EXISTS client_trusted_devices_access ON {DEVICES}")
    op.drop_table(DEVICES)
    op.execute(f"DROP POLICY IF EXISTS client_login_codes_access ON {TABLE}")
    op.drop_table(TABLE)
