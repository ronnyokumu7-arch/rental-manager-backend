"""add discount percent to invoices

Revision ID: 6c3442e07818
Revises: 9c4a7d2e1f60
Create Date: 2026-12-06 21:01:30.196863

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '6c3442e07818'
down_revision: Union[str, Sequence[str], None] = '9c4a7d2e1f60'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "invoices",
        sa.Column(
            "discount_percent",
            sa.Numeric(precision=5, scale=2),
            server_default="0",
            nullable=False,
        ),
    )
    op.create_check_constraint(
        "ck_invoices_discount_percent_range",
        "invoices",
        "discount_percent >= 0 AND discount_percent <= 100",
    )


def downgrade() -> None:
    op.drop_constraint(
        "ck_invoices_discount_percent_range",
        "invoices",
        type_="check",
    )
    op.drop_column("invoices", "discount_percent")
