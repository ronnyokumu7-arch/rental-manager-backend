"""Remembered devices for agency staff ("Remember me on this device").

user_devices: one row per browser a staff member chose to remember. Agency
rows are visible only inside their agency; platform admins (tenant_id NULL)
only to platform admins and the system. refresh_tokens.device_id links a
session to its device so removing the device ends its sessions.

Additive only: a new table and a new nullable column. No existing rows change.

Revision ID: b4d6f8a0c2e5
Revises: a8c2e4f6b1d3
"""
import sqlalchemy as sa
from alembic import op

revision = "b4d6f8a0c2e5"
down_revision = "a8c2e4f6b1d3"
branch_labels = None
depends_on = None

TABLE = "user_devices"
ACCESS = "(app_is_system() OR app_is_super_admin() OR (tenant_id = app_current_tenant_id()))"


def upgrade() -> None:
    op.create_table(
        TABLE,
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("tenant_id", sa.Integer(), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=True),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("token_hash", sa.String(length=64), nullable=False, unique=True),
        sa.Column("account_stamp", sa.String(length=32), nullable=False),
        sa.Column("label", sa.String(length=100), nullable=False),
        sa.Column("user_agent", sa.String(length=500), nullable=True),
        sa.Column("first_ip", sa.String(length=45), nullable=True),
        sa.Column("last_ip", sa.String(length=45), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("last_used_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("removed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "removed_by_user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True
        ),
    )
    op.create_index("ix_user_devices_tenant_id", TABLE, ["tenant_id"])
    op.create_index("ix_user_devices_user_id", TABLE, ["user_id"])
    op.create_index("ix_user_devices_user_active", TABLE, ["user_id", "removed_at"])

    op.execute(f"ALTER TABLE {TABLE} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {TABLE} FORCE ROW LEVEL SECURITY")
    op.execute(f"CREATE POLICY tenant_isolation ON {TABLE} USING {ACCESS} WITH CHECK {ACCESS}")

    op.add_column(
        "refresh_tokens",
        sa.Column(
            "device_id", sa.Integer(), sa.ForeignKey("user_devices.id", ondelete="SET NULL"), nullable=True
        ),
    )
    op.create_index("ix_refresh_tokens_device_id", "refresh_tokens", ["device_id"])


def downgrade() -> None:
    op.drop_index("ix_refresh_tokens_device_id", table_name="refresh_tokens")
    op.drop_column("refresh_tokens", "device_id")
    op.execute(f"DROP POLICY IF EXISTS tenant_isolation ON {TABLE}")
    op.drop_table(TABLE)
