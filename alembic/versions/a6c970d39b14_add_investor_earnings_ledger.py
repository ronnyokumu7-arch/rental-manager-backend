"""add investor earnings ledger

Revision ID: a6c970d39b14
Revises: f5d5077ca1ef
Create Date: 2026-12-09
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "a6c970d39b14"
down_revision: Union[str, Sequence[str], None] = "f5d5077ca1ef"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("vehicles", sa.Column("expected_lease_rate", sa.Numeric(10, 2), nullable=True))
    op.create_table(
        "investor_ledger_entries",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("tenant_id", sa.Integer(), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("investor_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("vehicle_id", sa.Integer(), sa.ForeignKey("vehicles.id", ondelete="SET NULL")),
        sa.Column("booking_id", sa.Integer(), sa.ForeignKey("bookings.id", ondelete="SET NULL")),
        sa.Column("contract_id", sa.Integer(), sa.ForeignKey("investor_contracts.id", ondelete="SET NULL")),
        sa.Column(
            "transaction_type",
            sa.Enum("revenue_share", "maintenance_deduction", "payout", name="investorledgertype"),
            nullable=False,
        ),
        sa.Column("amount", sa.Numeric(12, 2), nullable=False),
        sa.Column("currency_code", sa.String(3), nullable=False, server_default="KES"),
        sa.Column(
            "status",
            sa.Enum("pending", "cleared", "paid", name="investorledgerstatus"),
            nullable=False,
            server_default="cleared",
        ),
        sa.Column("description", sa.Text(), nullable=False),
        sa.Column("period_start", sa.Date(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("created_by", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL")),
        sa.UniqueConstraint("tenant_id", "booking_id", "period_start", name="uq_investor_ledger_booking_period"),
        sa.UniqueConstraint("tenant_id", "contract_id", "period_start", name="uq_investor_ledger_contract_period"),
    )
    op.create_index(
        "ix_investor_ledger_tenant_investor_date",
        "investor_ledger_entries",
        ["tenant_id", "investor_id", "created_at"],
    )
    op.create_index(
        "ix_investor_ledger_vehicle",
        "investor_ledger_entries",
        ["vehicle_id", "created_at"],
    )
    op.execute("ALTER TABLE investor_ledger_entries ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE investor_ledger_entries FORCE ROW LEVEL SECURITY")
    op.execute(
        """
        CREATE POLICY investor_ledger_isolation ON investor_ledger_entries
        USING (
            app_is_system()
            OR app_is_super_admin()
            OR (
                NOT app_is_investor()
                AND tenant_id = app_current_tenant_id()
            )
            OR (
                app_is_investor()
                AND tenant_id = app_current_tenant_id()
                AND investor_id = app_current_user_id()
            )
        )
        WITH CHECK (
            app_is_system()
            OR app_is_super_admin()
            OR (
                NOT app_is_investor()
                AND tenant_id = app_current_tenant_id()
            )
            OR (
                app_is_investor()
                AND tenant_id = app_current_tenant_id()
                AND investor_id = app_current_user_id()
            )
        )
        """
    )


def downgrade() -> None:
    op.execute("DROP POLICY IF EXISTS investor_ledger_isolation ON investor_ledger_entries")
    op.execute("ALTER TABLE investor_ledger_entries NO FORCE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE investor_ledger_entries DISABLE ROW LEVEL SECURITY")
    op.drop_index("ix_investor_ledger_vehicle", table_name="investor_ledger_entries")
    op.drop_index("ix_investor_ledger_tenant_investor_date", table_name="investor_ledger_entries")
    op.drop_table("investor_ledger_entries")
    sa.Enum(name="investorledgerstatus").drop(op.get_bind(), checkfirst=True)
    sa.Enum(name="investorledgertype").drop(op.get_bind(), checkfirst=True)
    op.drop_column("vehicles", "expected_lease_rate")
