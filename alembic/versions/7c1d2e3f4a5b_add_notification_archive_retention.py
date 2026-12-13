"""add soft archive and retention fields to notifications

Revision ID: 7c1d2e3f4a5b
Revises: f4a8b6c2d901
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "7c1d2e3f4a5b"
down_revision: Union[str, Sequence[str], None] = "f4a8b6c2d901"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "notifications",
        sa.Column("is_archived", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.add_column(
        "notifications",
        sa.Column("archived_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index(
        "ix_notifications_user_archived_created",
        "notifications",
        ["user_id", "is_archived", "created_at"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index("ix_notifications_user_archived_created", table_name="notifications")
    op.drop_column("notifications", "archived_at")
    op.drop_column("notifications", "is_archived")
