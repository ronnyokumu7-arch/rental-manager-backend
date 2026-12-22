"""Remembered devices for partners (same rules as agency staff).

partner_devices: one row per browser a partner chose to remember. Visible only
to that partner's own session and the system, never to the agency.
partner_refresh_tokens.device_id links a session to its device so removing the
device ends its sessions.

Additive only: a new table and a new nullable column. No existing rows change.

Revision ID: c5e7a9b1d3f6
Revises: b4d6f8a0c2e5
"""
import sqlalchemy as sa
from alembic import op

revision = "c5e7a9b1d3f6"
down_revision = "b4d6f8a0c2e5"
branch_labels = None
depends_on = None

TABLE = "partner_devices"
OWN = (
    "(app_is_system() OR app_is_super_admin() OR ((app_current_partner_id() IS NOT NULL)"
    " AND (partner_id = app_current_partner_id()) AND (tenant_id = app_current_partner_tenant_id())))"
)
SYSTEM = "(app_is_system() OR app_is_super_admin())"


def upgrade() -> None:
    op.create_table(
        TABLE,
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("tenant_id", sa.Integer(), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("partner_id", sa.Integer(), sa.ForeignKey("partners.id", ondelete="CASCADE"), nullable=False),
        sa.Column("token_hash", sa.String(length=64), nullable=False, unique=True),
        sa.Column("account_stamp", sa.String(length=32), nullable=False),
        sa.Column("label", sa.String(length=100), nullable=False),
        sa.Column("user_agent", sa.String(length=500), nullable=True),
        sa.Column("first_ip", sa.String(length=45), nullable=True),
        sa.Column("last_ip", sa.String(length=45), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("last_used_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("removed_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index("ix_partner_devices_partner_active", TABLE, ["partner_id", "removed_at"])

    op.execute(f"ALTER TABLE {TABLE} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {TABLE} FORCE ROW LEVEL SECURITY")
    op.execute(f"CREATE POLICY partner_devices_read ON {TABLE} FOR SELECT USING {OWN}")
    op.execute(f"CREATE POLICY partner_devices_insert ON {TABLE} FOR INSERT WITH CHECK {OWN}")
    op.execute(f"CREATE POLICY partner_devices_update ON {TABLE} FOR UPDATE USING {OWN} WITH CHECK {OWN}")
    op.execute(f"CREATE POLICY partner_devices_delete ON {TABLE} FOR DELETE USING {SYSTEM}")

    op.add_column(
        "partner_refresh_tokens",
        sa.Column(
            "device_id", sa.Integer(), sa.ForeignKey("partner_devices.id", ondelete="SET NULL"), nullable=True
        ),
    )
    op.create_index("ix_partner_refresh_tokens_device_id", "partner_refresh_tokens", ["device_id"])


def downgrade() -> None:
    op.drop_index("ix_partner_refresh_tokens_device_id", table_name="partner_refresh_tokens")
    op.drop_column("partner_refresh_tokens", "device_id")
    for name in ("read", "insert", "update", "delete"):
        op.execute(f"DROP POLICY IF EXISTS partner_devices_{name} ON {TABLE}")
    op.drop_table(TABLE)
