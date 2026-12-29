"""Clients: an optional KRA PIN (or foreign tax ID), printed on invoices and receipts.

Adds one empty column; nothing existing changes. The clients table's row
security already covers it. Downgrade removes the column.

Revision ID: f1c3e5a7b9d2
Revises: e8a0c2d4f6b1
"""
import sqlalchemy as sa
from alembic import op

revision = "f1c3e5a7b9d2"
down_revision = "e8a0c2d4f6b1"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("clients", sa.Column("tax_pin", sa.String(length=20), nullable=True))


def downgrade() -> None:
    op.drop_column("clients", "tax_pin")
