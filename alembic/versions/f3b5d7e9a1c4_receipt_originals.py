"""Receipts are sealed and kept, and the public check page checks them.

- invoices.check_token: a permanent, unguessable link for the check page
  (rentalgarage.co.ke/check/<token>), separate from the pay link (share_token), which
  expires. Every existing invoice gets one. Public pages may read an invoice by it
  (policy public_invoice_check_token).
- receipt_originals: the first print of each receipt, kept: a payment's receipt or
  the paid invoice, with its SHA-256 and its seal code. The agency may read and add
  rows; only the system may change or remove one.

Additive only: no existing value changes. Receipts printed before this have no
original (the check page says so).

Revision ID: f3b5d7e9a1c4
Revises: e1a3c5e7f9b2
Create Date: 2026-12-30
"""
import sqlalchemy as sa
from alembic import op

revision = "f3b5d7e9a1c4"
down_revision = "e1a3c5e7f9b2"
branch_labels = None
depends_on = None

TABLE = "receipt_originals"
PRIVILEGED = "(app_is_system() OR app_is_super_admin())"
AGENCY = "(tenant_id = app_current_tenant_id())"


TOKEN_SQL = "replace(gen_random_uuid()::text, '-', '') || replace(gen_random_uuid()::text, '-', '')"


def upgrade() -> None:
    op.execute("SELECT set_config('app.is_system', 'true', true)")
    # 64 random hex characters each (two random UUIDs, 244 random bits). Made by the
    # database too, so every insert works: the app running during the deploy, and
    # any insert that doesn't name the column.
    op.add_column(
        "invoices",
        sa.Column("check_token", sa.String(length=64), nullable=True, server_default=sa.text(TOKEN_SQL)),
    )
    op.execute(f"UPDATE invoices SET check_token = {TOKEN_SQL} WHERE check_token IS NULL")
    op.alter_column("invoices", "check_token", nullable=False)
    op.create_unique_constraint("uq_invoices_check_token", "invoices", ["check_token"])
    op.execute(
        "CREATE POLICY public_invoice_check_token ON invoices "
        "FOR SELECT USING (check_token = app_public_token())"
    )

    op.create_table(
        TABLE,
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("tenant_id", sa.Integer(), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("invoice_id", sa.Integer(), sa.ForeignKey("invoices.id", ondelete="CASCADE"), nullable=False),
        sa.Column("payment_id", sa.Integer(), sa.ForeignKey("payments.id", ondelete="SET NULL"), nullable=True),
        sa.Column("kind", sa.String(length=10), nullable=False),
        sa.Column("receipt_no", sa.String(length=40), nullable=False),
        sa.Column("seal_code", sa.String(length=14), nullable=False),
        sa.Column("amount", sa.Numeric(12, 2), nullable=False),
        sa.Column("currency_code", sa.String(length=3), nullable=False, server_default="KES"),
        sa.Column("issued_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("sha256", sa.String(length=64), nullable=False),
        sa.Column("file_url", sa.String(length=500), nullable=False),
        sa.Column("size_bytes", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("created_by", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.UniqueConstraint("invoice_id", "seal_code", name="uq_receipt_originals_invoice_seal"),
    )
    op.create_index("ix_receipt_originals_id", TABLE, ["id"])
    op.create_index("ix_receipt_originals_created_by", TABLE, ["created_by"])
    op.create_index("ix_receipt_originals_tenant_invoice", TABLE, ["tenant_id", "invoice_id"])
    op.create_index("ix_receipt_originals_payment", TABLE, ["payment_id"])

    op.execute(f"ALTER TABLE {TABLE} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {TABLE} FORCE ROW LEVEL SECURITY")
    op.execute(f"CREATE POLICY {TABLE}_read ON {TABLE} FOR SELECT USING ({PRIVILEGED} OR {AGENCY})")
    op.execute(f"CREATE POLICY {TABLE}_insert ON {TABLE} FOR INSERT WITH CHECK ({PRIVILEGED} OR {AGENCY})")
    op.execute(f"CREATE POLICY {TABLE}_update ON {TABLE} FOR UPDATE USING ({PRIVILEGED}) WITH CHECK ({PRIVILEGED})")
    op.execute(f"CREATE POLICY {TABLE}_delete ON {TABLE} FOR DELETE USING ({PRIVILEGED})")


def downgrade() -> None:
    op.execute("SELECT set_config('app.is_system', 'true', true)")
    op.drop_table(TABLE)
    op.execute("DROP POLICY IF EXISTS public_invoice_check_token ON invoices")
    op.drop_constraint("uq_invoices_check_token", "invoices", type_="unique")
    op.drop_column("invoices", "check_token")
