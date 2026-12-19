"""add_client_portal_auth_fields

Revision ID: 5b7d0a166208
Revises: fc2d497e9d08
Create Date: 2026-12-19 16:59:25.152172

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '5b7d0a166208'
down_revision: Union[str, Sequence[str], None] = 'fc2d497e9d08'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column('clients', sa.Column('password_hash', sa.String(length=255), nullable=True))
    op.add_column('clients', sa.Column('is_portal_user', sa.Boolean(), server_default='false', nullable=False))
    op.add_column('clients', sa.Column('last_login_at', sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_column('clients', 'last_login_at')
    op.drop_column('clients', 'is_portal_user')
    op.drop_column('clients', 'password_hash')