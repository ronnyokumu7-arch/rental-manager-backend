"""add_client_employment_type_to_drivers

Revision ID: fc2d497e9d08
Revises: 7c1d2e3f4a5b
Create Date: 2026-12-18 14:51:20.470365

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'fc2d497e9d08'
down_revision: Union[str, Sequence[str], None] = '7c1d2e3f4a5b'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.drop_constraint('ck_driver_employment_type_valid', 'drivers', type_='check')
    op.create_check_constraint(
        'ck_driver_employment_type_valid',
        'drivers',
        "employment_type IN ('in_house', 'contracted', 'client')"
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_constraint('ck_driver_employment_type_valid', 'drivers', type_='check')
    op.create_check_constraint(
        'ck_driver_employment_type_valid',
        'drivers',
        "employment_type IN ('in_house', 'contracted')"
    )
