"""add invoice kind

Revision ID: f5d5077ca1ef
Revises: 46b1879e28ad
Create Date: 2026-12-07 09:48:58.677449

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'f5d5077ca1ef'
down_revision: Union[str, Sequence[str], None] = '46b1879e28ad'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "invoices",
        sa.Column(
            "invoice_kind",
            sa.String(length=20),
            server_default="booking",
            nullable=False,
        ),
    )
def downgrade() -> None:
    op.drop_column("invoices", "invoice_kind")
