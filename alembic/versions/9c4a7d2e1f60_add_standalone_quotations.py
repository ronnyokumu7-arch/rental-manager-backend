"""add standalone quotations

Revision ID: 9c4a7d2e1f60
Revises: 67087a453139
Create Date: 2026-12-03
"""
from typing import Sequence, Union
from alembic import op
import sqlalchemy as sa

revision: str = "9c4a7d2e1f60"
down_revision: Union[str, Sequence[str], None] = "67087a453139"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "quotations",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("tenant_id", sa.Integer(), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("client_id", sa.Integer(), sa.ForeignKey("clients.id", ondelete="SET NULL"), nullable=True),
        sa.Column("vehicle_id", sa.Integer(), sa.ForeignKey("vehicles.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("booking_id", sa.Integer(), sa.ForeignKey("bookings.id", ondelete="SET NULL"), nullable=True),
        sa.Column("quotation_number", sa.String(30), nullable=False),
        sa.Column("status", sa.Enum("draft", "sent", "accepted", "declined", "expired", "cancelled", name="quotationstatus"), nullable=False, server_default="draft"),
        sa.Column("client_name", sa.String(255), nullable=False),
        sa.Column("client_email", sa.String(255), nullable=True),
        sa.Column("client_phone", sa.String(50), nullable=False),
        sa.Column("service_type", sa.String(30), nullable=False, server_default="selfdrive"),
        sa.Column("pickup_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("scheduled_return_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("pickup_location", sa.String(255), nullable=True),
        sa.Column("return_location", sa.String(255), nullable=True),
        sa.Column("destination", sa.String(255), nullable=True),
        sa.Column("service_details", sa.JSON(), nullable=True),
        sa.Column("toll_fees", sa.Numeric(10, 2), nullable=False, server_default="0"),
        sa.Column("parking_fees", sa.Numeric(10, 2), nullable=False, server_default="0"),
        sa.Column("delivery_fee", sa.Numeric(10, 2), nullable=False, server_default="0"),
        sa.Column("daily_rate", sa.Numeric(10, 2), nullable=False),
        sa.Column("amount_due", sa.Numeric(12, 2), nullable=False),
        sa.Column("discount_amount", sa.Numeric(12, 2), nullable=False, server_default="0"),
        sa.Column("currency_code", sa.String(3), nullable=False, server_default="KES"),
        sa.Column("notes", sa.Text(), nullable=True),
        sa.Column("share_token", sa.String(64), nullable=False, unique=True),
        sa.Column("share_token_expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("accepted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("created_by", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.UniqueConstraint("tenant_id", "quotation_number", name="uq_quotations_tenant_number"),
    )
    op.create_index("ix_quotations_tenant_id", "quotations", ["tenant_id"])
    op.create_index("ix_quotations_client_id", "quotations", ["client_id"])
    op.create_index("ix_quotations_vehicle_id", "quotations", ["vehicle_id"])
    op.create_index("ix_quotations_booking_id", "quotations", ["booking_id"], unique=True)
    op.create_index("ix_quotations_share_token", "quotations", ["share_token"], unique=True)
    op.create_index("ix_quotations_tenant_status_created", "quotations", ["tenant_id", "status", "created_at"])
    op.create_index("ix_quotations_expiry", "quotations", ["tenant_id", "status", "share_token_expires_at"])
    op.execute("ALTER TABLE quotations ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE quotations FORCE ROW LEVEL SECURITY")
    op.execute("""
        CREATE POLICY tenant_isolation ON quotations
        USING (app_is_system() OR app_is_super_admin() OR tenant_id = app_current_tenant_id())
        WITH CHECK (app_is_system() OR app_is_super_admin() OR tenant_id = app_current_tenant_id())
    """)
    op.execute("CREATE POLICY public_quotation_share_token ON quotations FOR SELECT USING (share_token = app_public_token())")


def downgrade() -> None:
    op.execute("DROP POLICY IF EXISTS public_quotation_share_token ON quotations")
    op.execute("DROP POLICY IF EXISTS tenant_isolation ON quotations")
    op.drop_index("ix_quotations_expiry", table_name="quotations")
    op.drop_table("quotations")
    op.execute("DROP TYPE IF EXISTS quotationstatus")
