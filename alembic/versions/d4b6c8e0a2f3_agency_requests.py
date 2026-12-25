"""Demo requests from the landing site (agency_requests).

A new, empty table: agencies leave their details on rentalgarage.co.ke and
Rental Garage's super-admins review them. Nothing existing changes.

Row security (forced): only super-admins and the system context can see or
change rows. Agencies, partners, clients and public visitors never can; the
public form writes through the system context in one narrow endpoint.

Revision ID: d4b6c8e0a2f3
Revises: c2e4a6b8d0f1
"""
import sqlalchemy as sa
from alembic import op

revision = "d4b6c8e0a2f3"
down_revision = "c2e4a6b8d0f1"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "agency_requests",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("agency_name", sa.String(200), nullable=False),
        sa.Column("contact_name", sa.String(150), nullable=False),
        sa.Column("email", sa.String(255), nullable=False),
        sa.Column("phone", sa.String(30), nullable=False),
        sa.Column("fleet_size", sa.String(10), nullable=False),
        sa.Column("town", sa.String(100), nullable=False),
        sa.Column("message", sa.Text(), nullable=True),
        sa.Column("status", sa.String(20), nullable=False, server_default="new"),
        sa.Column("review_note", sa.Text(), nullable=True),
        sa.Column("reviewed_by", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("reviewed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("tenant_id", sa.Integer(), sa.ForeignKey("tenants.id", ondelete="SET NULL"), nullable=True),
        sa.Column("ip_hash", sa.String(64), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint("status IN ('new', 'approved', 'rejected')", name="ck_agency_requests_status"),
        sa.CheckConstraint("fleet_size IN ('1-5', '6-15', '16-40', '41+')", name="ck_agency_requests_fleet_size"),
    )
    op.create_index("ix_agency_requests_status_created", "agency_requests", ["status", "created_at"])
    op.create_index("ix_agency_requests_email_created", "agency_requests", ["email", "created_at"])
    op.create_index("ix_agency_requests_ip_created", "agency_requests", ["ip_hash", "created_at"])
    op.execute("ALTER TABLE agency_requests ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE agency_requests FORCE ROW LEVEL SECURITY")
    op.execute("""
        CREATE POLICY platform_only ON agency_requests
        USING (app_is_system() OR app_is_super_admin())
        WITH CHECK (app_is_system() OR app_is_super_admin())
    """)


def downgrade() -> None:
    op.execute("DROP POLICY IF EXISTS platform_only ON agency_requests")
    op.drop_index("ix_agency_requests_ip_created", table_name="agency_requests")
    op.drop_index("ix_agency_requests_email_created", table_name="agency_requests")
    op.drop_index("ix_agency_requests_status_created", table_name="agency_requests")
    op.drop_table("agency_requests")
