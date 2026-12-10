"""snapshot investor lease rate on booking creation

Revision ID: b2d9e3f7a410
Revises: a6c970d39b14
Create Date: 2026-12-10
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "b2d9e3f7a410"
down_revision: Union[str, Sequence[str], None] = "a6c970d39b14"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "bookings",
        sa.Column("investor_lease_rate", sa.Numeric(10, 2), nullable=True),
    )
    op.add_column(
        "bookings",
        sa.Column("investor_lease_rate_type", sa.String(length=20), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("bookings", "investor_lease_rate_type")
    op.drop_column("bookings", "investor_lease_rate")
