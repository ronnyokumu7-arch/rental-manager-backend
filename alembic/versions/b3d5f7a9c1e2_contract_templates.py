"""Contracts record the template they were signed on.

Adds template ("classic@1") and template_source ("plan", "free", later "purchase")
to contracts and contract_versions, both empty. Nothing already saved is changed:
an empty template means Classic 1, the only contract there was before templates,
so every contract signed before this release keeps drawing exactly as it does.
See app/services/document_templates.py.

Revision ID: b3d5f7a9c1e2
Revises: a8c4e6f0b2d5
Create Date: 2026-12-30
"""
import sqlalchemy as sa
from alembic import op

revision = "b3d5f7a9c1e2"
down_revision = "a8c4e6f0b2d5"
branch_labels = None
depends_on = None

TABLES = ("contracts", "contract_versions")


def upgrade() -> None:
    for table in TABLES:
        op.add_column(table, sa.Column("template", sa.String(length=40), nullable=True))
        op.add_column(table, sa.Column("template_source", sa.String(length=20), nullable=True))


def downgrade() -> None:
    for table in TABLES:
        op.drop_column(table, "template_source")
        op.drop_column(table, "template")
