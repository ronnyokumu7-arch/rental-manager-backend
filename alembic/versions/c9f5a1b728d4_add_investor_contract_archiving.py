"""add investor contract archiving

Revision ID: c9f5a1b728d4
Revises: b2d9e3f7a410
Create Date: 2026-12-10
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "c9f5a1b728d4"
down_revision: Union[str, Sequence[str], None] = "b2d9e3f7a410"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "investor_contracts",
        sa.Column("archived_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index(
        "ix_investor_contracts_tenant_archived",
        "investor_contracts",
        ["tenant_id", "archived_at"],
    )


def downgrade() -> None:
    op.drop_index("ix_investor_contracts_tenant_archived", table_name="investor_contracts")
    op.drop_column("investor_contracts", "archived_at")
