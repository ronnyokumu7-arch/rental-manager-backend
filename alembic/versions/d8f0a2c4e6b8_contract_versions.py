"""Contract versions: keep what the client signed when booking dates change.

- contracts.version (starts at 1 for every existing contract).
- contract_versions: one row per earlier signed version (dates, days, price,
  signature). Rows are visible only inside their agency (and to platform admins
  and the system).

Additive only: a new column with a default and a new table. No existing rows change.

Revision ID: d8f0a2c4e6b8
Revises: c6e8a0b2d4f6
"""
import sqlalchemy as sa
from alembic import op

revision = "d8f0a2c4e6b8"
down_revision = "c6e8a0b2d4f6"
branch_labels = None
depends_on = None

TABLE = "contract_versions"
ACCESS = "(app_is_system() OR app_is_super_admin() OR (tenant_id = app_current_tenant_id()))"


def upgrade() -> None:
    op.add_column("contracts", sa.Column("version", sa.Integer(), nullable=False, server_default="1"))

    op.create_table(
        TABLE,
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("tenant_id", sa.Integer(), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("contract_id", sa.Integer(), sa.ForeignKey("contracts.id", ondelete="CASCADE"), nullable=False),
        sa.Column("booking_id", sa.Integer(), sa.ForeignKey("bookings.id", ondelete="CASCADE"), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("pickup_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("return_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("billable_days", sa.Integer(), nullable=True),
        sa.Column("daily_rate", sa.Numeric(12, 2), nullable=True),
        sa.Column("total_amount", sa.Numeric(12, 2), nullable=True),
        sa.Column("currency_code", sa.String(length=3), nullable=False, server_default="KES"),
        sa.Column("signature_image_path", sa.String(length=500), nullable=True),
        sa.Column("client_signed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("reason", sa.String(length=300), nullable=True),
        sa.Column("replaced_by", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("created_by", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.UniqueConstraint("contract_id", "version", name="uq_contract_versions_contract_version"),
    )
    op.create_index("ix_contract_versions_id", TABLE, ["id"])
    op.create_index("ix_contract_versions_created_by", TABLE, ["created_by"])
    op.create_index("ix_contract_versions_tenant_contract", TABLE, ["tenant_id", "contract_id"])

    op.execute(f"ALTER TABLE {TABLE} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {TABLE} FORCE ROW LEVEL SECURITY")
    op.execute(f"CREATE POLICY tenant_isolation ON {TABLE} USING {ACCESS} WITH CHECK {ACCESS}")


def downgrade() -> None:
    op.execute(f"DROP POLICY IF EXISTS tenant_isolation ON {TABLE}")
    op.drop_table(TABLE)
    op.drop_column("contracts", "version")
