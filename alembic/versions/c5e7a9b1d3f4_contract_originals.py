"""Signed contracts keep their original, and a public page checks them.

- contracts.check_token: a permanent, unguessable link for the public check page
  (/check/<token>); every existing contract gets one. Public pages may read a
  contract by it (policy public_contract_check_token), like the signing link.
- contract_originals: the signed PDF of each version, its SHA-256, its seal code.
  The agency may read and add rows; only the system may change or remove one.

Additive only: no existing value changes. Contracts signed before this have no
original (the check page says so).

Revision ID: c5e7a9b1d3f4
Revises: b3d5f7a9c1e2
Create Date: 2026-12-30
"""
import sqlalchemy as sa
from alembic import op

revision = "c5e7a9b1d3f4"
down_revision = "b3d5f7a9c1e2"
branch_labels = None
depends_on = None

TABLE = "contract_originals"
PRIVILEGED = "(app_is_system() OR app_is_super_admin())"
AGENCY = "(tenant_id = app_current_tenant_id())"


def upgrade() -> None:
    op.execute("SELECT set_config('app.is_system', 'true', true)")
    op.add_column("contracts", sa.Column("check_token", sa.String(length=64), nullable=True))
    # 64 random hex characters each (two random UUIDs, 244 random bits).
    op.execute(
        "UPDATE contracts SET check_token = replace(gen_random_uuid()::text, '-', '') "
        "|| replace(gen_random_uuid()::text, '-', '') WHERE check_token IS NULL"
    )
    op.alter_column("contracts", "check_token", nullable=False)
    op.create_unique_constraint("uq_contracts_check_token", "contracts", ["check_token"])
    op.execute(
        "CREATE POLICY public_contract_check_token ON contracts "
        "FOR SELECT USING (check_token = app_public_token())"
    )

    op.create_table(
        TABLE,
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("tenant_id", sa.Integer(), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("contract_id", sa.Integer(), sa.ForeignKey("contracts.id", ondelete="CASCADE"), nullable=False),
        sa.Column("booking_id", sa.Integer(), sa.ForeignKey("bookings.id", ondelete="CASCADE"), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("seal_code", sa.String(length=14), nullable=False),
        sa.Column("sha256", sa.String(length=64), nullable=False),
        sa.Column("file_url", sa.String(length=500), nullable=False),
        sa.Column("size_bytes", sa.Integer(), nullable=False),
        sa.Column("template", sa.String(length=40), nullable=True),
        sa.Column("signed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("created_by", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.UniqueConstraint("contract_id", "version", name="uq_contract_originals_contract_version"),
    )
    op.create_index("ix_contract_originals_id", TABLE, ["id"])
    op.create_index("ix_contract_originals_created_by", TABLE, ["created_by"])
    op.create_index("ix_contract_originals_tenant_contract", TABLE, ["tenant_id", "contract_id"])
    op.create_index("ix_contract_originals_seal", TABLE, ["contract_id", "seal_code"])

    op.execute(f"ALTER TABLE {TABLE} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {TABLE} FORCE ROW LEVEL SECURITY")
    op.execute(f"CREATE POLICY {TABLE}_read ON {TABLE} FOR SELECT USING ({PRIVILEGED} OR {AGENCY})")
    op.execute(f"CREATE POLICY {TABLE}_insert ON {TABLE} FOR INSERT WITH CHECK ({PRIVILEGED} OR {AGENCY})")
    op.execute(f"CREATE POLICY {TABLE}_update ON {TABLE} FOR UPDATE USING ({PRIVILEGED}) WITH CHECK ({PRIVILEGED})")
    op.execute(f"CREATE POLICY {TABLE}_delete ON {TABLE} FOR DELETE USING ({PRIVILEGED})")


def downgrade() -> None:
    op.execute("SELECT set_config('app.is_system', 'true', true)")
    op.drop_table(TABLE)
    op.execute("DROP POLICY IF EXISTS public_contract_check_token ON contracts")
    op.drop_constraint("uq_contracts_check_token", "contracts", type_="unique")
    op.drop_column("contracts", "check_token")
