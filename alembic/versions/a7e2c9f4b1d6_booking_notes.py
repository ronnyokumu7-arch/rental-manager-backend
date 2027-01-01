"""Booking notes: staff notes on a booking ("client calls on landing").

Adds one empty, optional column; nothing existing changes. Downgrade removes it.

Revision ID: a7e2c9f4b1d6
Revises: d9f1b3c5e7a9
Create Date: 2027-01-01
"""
import sqlalchemy as sa
from alembic import op

revision = "a7e2c9f4b1d6"
down_revision = "d9f1b3c5e7a9"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("bookings", sa.Column("notes", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("bookings", "notes")
