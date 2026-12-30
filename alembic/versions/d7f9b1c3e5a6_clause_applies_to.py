"""Each clause can say which services it applies to.

tenant_policies.applies_to: a JSON list of services (selfdrive, pro_driver,
airport_transfer, wedding), empty = every service. Every existing clause stays
empty, so every contract reads exactly as before until an agency chooses.

Revision ID: d7f9b1c3e5a6
Revises: c5e7a9b1d3f4
Create Date: 2026-12-30
"""
import sqlalchemy as sa
from alembic import op

revision = "d7f9b1c3e5a6"
down_revision = "c5e7a9b1d3f4"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("tenant_policies", sa.Column("applies_to", sa.JSON(), nullable=True))


def downgrade() -> None:
    op.drop_column("tenant_policies", "applies_to")
