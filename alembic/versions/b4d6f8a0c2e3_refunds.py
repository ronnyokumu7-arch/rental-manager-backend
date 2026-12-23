"""Refunds: money paid back to a client, as its own record.

One row per payout, or per decision to keep overpaid money (kind "kept"; no
money moves). The client's original payment is never edited. What is
still owed back is worked out from invoices, payments and refunds, not stored.
Rows are visible only inside their agency (and to platform admins and the system).

Additive only: a new table. No existing rows change.

Revision ID: b4d6f8a0c2e3
Revises: a3c5e7f9b1d4
"""
import sqlalchemy as sa
from alembic import op

revision = "b4d6f8a0c2e3"
down_revision = "a3c5e7f9b1d4"
branch_labels = None
depends_on = None

TABLE = "refunds"
ACCESS = "(app_is_system() OR app_is_super_admin() OR (tenant_id = app_current_tenant_id()))"


def upgrade() -> None:
    op.create_table(
        TABLE,
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("tenant_id", sa.Integer(), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("booking_id", sa.Integer(), sa.ForeignKey("bookings.id", ondelete="SET NULL"), nullable=True),
        sa.Column("amount", sa.Numeric(12, 2), nullable=False),
        sa.Column("currency_code", sa.String(length=3), nullable=False, server_default="KES"),
        sa.Column("kind", sa.String(length=10), nullable=False, server_default="paid"),
        sa.Column("method", sa.String(length=20), nullable=True),
        sa.Column("reference", sa.String(length=100), nullable=True),
        sa.Column("reason", sa.String(length=300), nullable=True),
        sa.Column("status", sa.String(length=20), nullable=False, server_default="completed"),
        sa.Column("paid_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("recorded_by", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("voided_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("voided_by", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("void_reason", sa.String(length=300), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("created_by", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.CheckConstraint("amount > 0", name="ck_refunds_amount_positive"),
        sa.CheckConstraint("kind = 'kept' OR method IS NOT NULL", name="ck_refunds_paid_has_method"),
    )
    op.create_index("ix_refunds_id", TABLE, ["id"])
    op.create_index("ix_refunds_created_by", TABLE, ["created_by"])
    op.create_index("ix_refunds_tenant_booking", TABLE, ["tenant_id", "booking_id"])
    op.create_index("ix_refunds_tenant_status_paid", TABLE, ["tenant_id", "status", "paid_at"])

    op.execute(f"ALTER TABLE {TABLE} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {TABLE} FORCE ROW LEVEL SECURITY")
    op.execute(f"CREATE POLICY tenant_isolation ON {TABLE} USING {ACCESS} WITH CHECK {ACCESS}")


def downgrade() -> None:
    op.execute(f"DROP POLICY IF EXISTS tenant_isolation ON {TABLE}")
    op.drop_table(TABLE)
