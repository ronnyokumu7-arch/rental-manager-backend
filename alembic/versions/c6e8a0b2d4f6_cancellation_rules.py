"""Cancellation rules per agency, on tenant_profiles.

cancel_free_hours     free to cancel until this many hours before pickup (24)
cancel_late_fee_days  later than that, the client pays this many days' rental (1)
no_show_fee_percent   a no-show pays this share of the booking (100)

The defaults match the default contract's Cancellation Policy wording, so every
agency keeps the rule its contracts already state. Additive only: three columns
with defaults; existing rows get the defaults.

Revision ID: c6e8a0b2d4f6
Revises: b4d6f8a0c2e3
"""
import sqlalchemy as sa
from alembic import op

revision = "c6e8a0b2d4f6"
down_revision = "b4d6f8a0c2e3"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("tenant_profiles", sa.Column("cancel_free_hours", sa.Integer(), nullable=False, server_default="24"))
    op.add_column(
        "tenant_profiles", sa.Column("cancel_late_fee_days", sa.Numeric(4, 1), nullable=False, server_default="1")
    )
    op.add_column(
        "tenant_profiles", sa.Column("no_show_fee_percent", sa.Integer(), nullable=False, server_default="100")
    )


def downgrade() -> None:
    op.drop_column("tenant_profiles", "no_show_fee_percent")
    op.drop_column("tenant_profiles", "cancel_late_fee_days")
    op.drop_column("tenant_profiles", "cancel_free_hours")
