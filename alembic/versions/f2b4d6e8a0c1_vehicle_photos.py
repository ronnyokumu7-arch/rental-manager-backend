"""Car photos: vehicle_photos.

One row per photo of an agency's car; position 0 is the cover. Rows are
visible only inside their agency (and to platform admins and the system).

Additive only: a new table. No existing rows change.

Revision ID: f2b4d6e8a0c1
Revises: e1a3c5e7b9d2
"""
import sqlalchemy as sa
from alembic import op

revision = "f2b4d6e8a0c1"
down_revision = "e1a3c5e7b9d2"
branch_labels = None
depends_on = None

TABLE = "vehicle_photos"
ACCESS = "(app_is_system() OR app_is_super_admin() OR (tenant_id = app_current_tenant_id()))"


def upgrade() -> None:
    op.create_table(
        TABLE,
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("tenant_id", sa.Integer(), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("vehicle_id", sa.Integer(), sa.ForeignKey("vehicles.id", ondelete="CASCADE"), nullable=False),
        sa.Column("url", sa.String(length=500), nullable=False),
        sa.Column("position", sa.Integer(), nullable=False, server_default="0"),
        sa.Column(
            "uploaded_by_user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index("ix_vehicle_photos_tenant_id", TABLE, ["tenant_id"])
    op.create_index("ix_vehicle_photos_vehicle_position", TABLE, ["vehicle_id", "position"])

    op.execute(f"ALTER TABLE {TABLE} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {TABLE} FORCE ROW LEVEL SECURITY")
    op.execute(f"CREATE POLICY tenant_isolation ON {TABLE} USING {ACCESS} WITH CHECK {ACCESS}")


def downgrade() -> None:
    op.execute(f"DROP POLICY IF EXISTS tenant_isolation ON {TABLE}")
    op.drop_table(TABLE)
