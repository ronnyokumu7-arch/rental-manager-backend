"""Sign a team member out everywhere: users.sessions_ended_at

Revision ID: e1a3c5e7b9d2
Revises: d7f9b1c3e5a8
Create Date: 2026-12-23

When an agency admin (or platform admin) signs someone out everywhere, this
records the moment. Access and refresh tokens issued before it stop working,
the same way a password change ends older sign-ins. Nullable, no backfill.
"""
from alembic import op
import sqlalchemy as sa


revision = "e1a3c5e7b9d2"
down_revision = "d7f9b1c3e5a8"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("users", sa.Column("sessions_ended_at", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    op.drop_column("users", "sessions_ended_at")
