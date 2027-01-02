"""Corporate clients: companies, company_contacts, company_documents, company_members.

Additive only: four new tables. No existing table or row changes.
Rows are visible only inside their agency (and to platform admins and the system).

Revision ID: c9e1a3b5d7f0
Revises: b8d0f2a4c6e9
Create Date: 2027-01-02
"""
import sqlalchemy as sa
from alembic import op

revision = "c9e1a3b5d7f0"
down_revision = "b8d0f2a4c6e9"
branch_labels = None
depends_on = None

TABLES = ("companies", "company_contacts", "company_documents", "company_members")
ACCESS = "(app_is_system() OR app_is_super_admin() OR (tenant_id = app_current_tenant_id()))"


def _base(*extra):
    return [
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("tenant_id", sa.Integer(), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
        *extra,
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("created_by", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
    ]


def _company():
    return sa.Column("company_id", sa.Integer(), sa.ForeignKey("companies.id", ondelete="CASCADE"), nullable=False)


def _user(name):
    return sa.Column(name, sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True)


def upgrade() -> None:
    op.create_table(
        "companies",
        *_base(
            sa.Column("country", sa.String(2), nullable=False, server_default="KE"),
            sa.Column("name", sa.String(200), nullable=False),
            sa.Column("trading_name", sa.String(200), nullable=True),
            sa.Column("company_type", sa.String(30), nullable=True),
            sa.Column("registration_number", sa.String(60), nullable=True),
            sa.Column("tax_id", sa.String(30), nullable=True),
            sa.Column("address", sa.String(500), nullable=True),
            sa.Column("phone", sa.String(50), nullable=True),
            sa.Column("email", sa.String(255), nullable=True),
            sa.Column("website", sa.String(255), nullable=True),
            sa.Column("notes", sa.Text(), nullable=True),
            sa.Column("status", sa.String(20), nullable=False, server_default="pending"),
            sa.Column("status_reason", sa.String(500), nullable=True),
            sa.Column("approved_at", sa.DateTime(timezone=True), nullable=True),
            _user("approved_by"),
            sa.Column("free_email_reason", sa.String(500), nullable=True),
            sa.Column("free_email_allowed_at", sa.DateTime(timezone=True), nullable=True),
            _user("free_email_allowed_by"),
            sa.Column("is_archived", sa.Boolean(), nullable=False, server_default="false"),
            sa.Column("archived_at", sa.DateTime(timezone=True), nullable=True),
        ),
        sa.CheckConstraint("status IN ('pending', 'approved', 'rejected', 'suspended')", name="ck_companies_status"),
        sa.UniqueConstraint("tenant_id", "tax_id", name="uq_companies_tenant_tax_id"),
        sa.UniqueConstraint("tenant_id", "registration_number", name="uq_companies_tenant_registration"),
    )
    op.create_index("ix_companies_tenant_archived_status", "companies", ["tenant_id", "is_archived", "status"])

    op.create_table(
        "company_contacts",
        *_base(
            _company(),
            sa.Column("role", sa.String(20), nullable=False),
            sa.Column("full_name", sa.String(255), nullable=False),
            sa.Column("job_title", sa.String(120), nullable=True),
            sa.Column("phone", sa.String(50), nullable=True),
            sa.Column("email", sa.String(255), nullable=True),
        ),
        sa.CheckConstraint("role IN ('admin', 'finance', 'signatory')", name="ck_company_contacts_role"),
        sa.UniqueConstraint("company_id", "role", name="uq_company_contacts_role"),
    )
    op.create_table(
        "company_documents",
        *_base(
            _company(),
            sa.Column("kind", sa.String(40), nullable=False),
            sa.Column("url", sa.String(500), nullable=False),
            sa.Column("file_name", sa.String(255), nullable=True),
            sa.Column("content_type", sa.String(100), nullable=True),
        ),
        sa.UniqueConstraint("company_id", "kind", name="uq_company_documents_kind"),
    )
    op.create_table(
        "company_members",
        *_base(
            _company(),
            sa.Column("client_id", sa.Integer(), sa.ForeignKey("clients.id", ondelete="CASCADE"), nullable=False),
            sa.Column("work_email", sa.String(255), nullable=True),
            sa.Column("left_at", sa.DateTime(timezone=True), nullable=True),
            _user("removed_by"),
        ),
    )
    op.create_index("ix_company_members_company_id", "company_members", ["company_id"])
    op.create_index("ix_company_members_client", "company_members", ["client_id"])
    op.create_index(
        "uq_company_members_current", "company_members", ["client_id"],
        unique=True, postgresql_where=sa.text("left_at IS NULL"),
    )

    for table in TABLES:
        op.create_index(f"ix_{table}_created_by", table, ["created_by"])
        if table != "companies":
            op.create_index(f"ix_{table}_tenant_id", table, ["tenant_id"])
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        op.execute(f"CREATE POLICY tenant_isolation ON {table} USING {ACCESS} WITH CHECK {ACCESS}")


def downgrade() -> None:
    for table in reversed(TABLES):
        op.execute(f"DROP POLICY IF EXISTS tenant_isolation ON {table}")
        op.drop_table(table)
