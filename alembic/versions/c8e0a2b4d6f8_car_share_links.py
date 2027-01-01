"""Car share links: one public link per car, like a WhatsApp catalogue item.

- car_share_links: the link's random code, "Ask for price", who made it, and
  when it was revoked. At most one live link per car.
- Row security: agency isolation as every tenant table, plus one narrow read
  for visitors: the row whose code equals the code the visitor sent
  (app.public_token). The public page then narrows itself to that one agency.

Adds only; nothing existing changes. Downgrade removes the table.

Revision ID: c8e0a2b4d6f8
Revises: b6d8f0a2c4e7
Create Date: 2027-01-01
"""
import sqlalchemy as sa
from alembic import op

revision = "c8e0a2b4d6f8"
down_revision = "b6d8f0a2c4e7"
branch_labels = None
depends_on = None

ISOLATION = "app_is_system() OR app_is_super_admin() OR tenant_id = app_current_tenant_id()"


def upgrade() -> None:
    op.create_table(
        "car_share_links",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("tenant_id", sa.Integer(), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("vehicle_id", sa.Integer(), sa.ForeignKey("vehicles.id", ondelete="CASCADE"), nullable=False),
        sa.Column("code", sa.String(32), nullable=False, unique=True),
        sa.Column("hide_price", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("created_by", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index("ix_car_share_links_tenant_vehicle", "car_share_links", ["tenant_id", "vehicle_id"])
    op.create_index(
        "uq_car_share_links_live_vehicle",
        "car_share_links",
        ["vehicle_id"],
        unique=True,
        postgresql_where=sa.text("revoked_at IS NULL"),
    )
    op.execute("ALTER TABLE car_share_links ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE car_share_links FORCE ROW LEVEL SECURITY")
    op.execute(f"CREATE POLICY tenant_isolation ON car_share_links USING ({ISOLATION}) WITH CHECK ({ISOLATION})")
    op.execute(
        "CREATE POLICY car_share_by_code ON car_share_links FOR SELECT "
        "USING (code = app_public_token())"
    )


def downgrade() -> None:
    op.drop_table("car_share_links")
