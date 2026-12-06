"""increase invoice discount precision

Revision ID: 46b1879e28ad
Revises: 6c3442e07818
Create Date: 2026-12-06 23:56:23.747714

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '46b1879e28ad'
down_revision: Union[str, Sequence[str], None] = '6c3442e07818'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.alter_column(
        "invoices",
        "discount_percent",
        existing_type=sa.Numeric(precision=5, scale=2),
        type_=sa.Numeric(precision=9, scale=6),
        existing_server_default=sa.text("0"),
        existing_nullable=False,
    )


def downgrade() -> None:
    op.alter_column(
        "invoices",
        "discount_percent",
        existing_type=sa.Numeric(precision=9, scale=6),
        type_=sa.Numeric(precision=5, scale=2),
        existing_server_default=sa.text("0"),
        existing_nullable=False,
    )
