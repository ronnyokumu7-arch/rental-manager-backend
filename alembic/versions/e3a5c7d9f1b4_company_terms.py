"""Company terms: what a corporate client signs once, and the admin's exception for one trip.

Additive only: one new table, and three empty columns on bookings. No existing row changes.
Rows are visible only inside their agency, plus the one row whose signing link was opened.

Revision ID: e3a5c7d9f1b4
Revises: d1f3b5c7e9a2
Create Date: 2027-01-02
"""
import sqlalchemy as sa
from alembic import op

revision = "e3a5c7d9f1b4"
down_revision = "d1f3b5c7e9a2"
branch_labels = None
depends_on = None

ACCESS = "(app_is_system() OR app_is_super_admin() OR (tenant_id = app_current_tenant_id()))"


def upgrade() -> None:
    op.create_table(
        "company_terms",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("tenant_id", sa.Integer(), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("company_id", sa.Integer(), sa.ForeignKey("companies.id", ondelete="CASCADE"), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(20), nullable=False, server_default="sent"),
        sa.Column("share_token", sa.String(36), nullable=True, unique=True),
        sa.Column("share_token_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("signer_name", sa.String(255), nullable=True),
        sa.Column("signer_title", sa.String(120), nullable=True),
        sa.Column("signature_url", sa.String(500), nullable=True),
        sa.Column("signed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("clauses", sa.JSON(), nullable=True),
        sa.Column("parties", sa.JSON(), nullable=True),
        sa.Column("wording_hash", sa.String(64), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("created_by", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.CheckConstraint("status IN ('sent', 'signed')", name="ck_company_terms_status"),
        sa.UniqueConstraint("company_id", "version", name="uq_company_terms_version"),
    )
    op.create_index("ix_company_terms_tenant_id", "company_terms", ["tenant_id"])
    op.create_index("ix_company_terms_created_by", "company_terms", ["created_by"])
    op.create_index("uq_company_terms_waiting", "company_terms", ["company_id"],
                    unique=True, postgresql_where=sa.text("status = 'sent'"))
    op.execute("ALTER TABLE company_terms ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE company_terms FORCE ROW LEVEL SECURITY")
    op.execute(f"CREATE POLICY tenant_isolation ON company_terms USING {ACCESS} WITH CHECK {ACCESS}")
    op.execute("CREATE POLICY public_company_terms_share_token ON company_terms "
               "FOR SELECT USING (share_token = app_public_token())")

    op.add_column("bookings", sa.Column("company_terms_waived_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("bookings", sa.Column("company_terms_waived_by", sa.Integer(), nullable=True))
    op.add_column("bookings", sa.Column("company_terms_waived_reason", sa.String(500), nullable=True))
    op.create_foreign_key("fk_bookings_terms_waived_by", "bookings", "users",
                          ["company_terms_waived_by"], ["id"], ondelete="SET NULL")


def downgrade() -> None:
    op.drop_constraint("fk_bookings_terms_waived_by", "bookings", type_="foreignkey")
    for column in ("company_terms_waived_reason", "company_terms_waived_by", "company_terms_waived_at"):
        op.drop_column("bookings", column)
    op.execute("DROP POLICY IF EXISTS public_company_terms_share_token ON company_terms")
    op.execute("DROP POLICY IF EXISTS tenant_isolation ON company_terms")
    op.drop_table("company_terms")
