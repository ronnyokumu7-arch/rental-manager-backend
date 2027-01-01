"""Catalogue links: one public link per agency listing every car it may share.

- catalogue_links: the link's random code, who made it, when it was revoked.
  At most one live link per agency.
- Row security: agency isolation as every tenant table, plus one narrow read
  for visitors: the row whose code equals the code the visitor sent
  (app.public_token). The public page then narrows itself to that one agency.

Adds only; nothing existing changes. Downgrade removes the table.

Revision ID: d9f1b3c5e7a9
Revises: c8e0a2b4d6f8
Create Date: 2027-01-01
"""
import sqlalchemy as sa
from alembic import op

revision = "d9f1b3c5e7a9"
down_revision = "c8e0a2b4d6f8"
branch_labels = None
depends_on = None

ISOLATION = "app_is_system() OR app_is_super_admin() OR tenant_id = app_current_tenant_id()"


def upgrade() -> None:
    op.create_table(
        "catalogue_links",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("tenant_id", sa.Integer(), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("code", sa.String(32), nullable=False, unique=True),
        sa.Column("created_by", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index(
        "uq_catalogue_links_live_tenant",
        "catalogue_links",
        ["tenant_id"],
        unique=True,
        postgresql_where=sa.text("revoked_at IS NULL"),
    )
    op.execute("ALTER TABLE catalogue_links ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE catalogue_links FORCE ROW LEVEL SECURITY")
    op.execute(f"CREATE POLICY tenant_isolation ON catalogue_links USING ({ISOLATION}) WITH CHECK ({ISOLATION})")
    op.execute(
        "CREATE POLICY catalogue_by_code ON catalogue_links FOR SELECT "
        "USING (code = app_public_token())"
    )


def downgrade() -> None:
    op.drop_table("catalogue_links")
