"""Bookings a company pays for: bookings.company_id, its order number and who approved it.

Additive only: three empty columns and an index. Every existing booking stays private
(company_id empty) and nothing about it changes.

Revision ID: d1f3b5c7e9a2
Revises: c9e1a3b5d7f0
Create Date: 2027-01-02
"""
import sqlalchemy as sa
from alembic import op

revision = "d1f3b5c7e9a2"
down_revision = "c9e1a3b5d7f0"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("bookings", sa.Column("company_id", sa.Integer(), nullable=True))
    op.add_column("bookings", sa.Column("company_order_number", sa.String(60), nullable=True))
    op.add_column("bookings", sa.Column("company_approved_by", sa.String(150), nullable=True))
    op.create_foreign_key("fk_bookings_company", "bookings", "companies", ["company_id"], ["id"])
    op.create_index("ix_bookings_company", "bookings", ["company_id"],
                    postgresql_where=sa.text("company_id IS NOT NULL"))


def downgrade() -> None:
    op.drop_index("ix_bookings_company", table_name="bookings")
    op.drop_constraint("fk_bookings_company", "bookings", type_="foreignkey")
    op.drop_column("bookings", "company_approved_by")
    op.drop_column("bookings", "company_order_number")
    op.drop_column("bookings", "company_id")
