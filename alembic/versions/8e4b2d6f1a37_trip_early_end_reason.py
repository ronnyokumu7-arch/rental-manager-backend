"""why a running trip was ended early

Revision ID: 8e4b2d6f1a37
Revises: 3c1f9a7d2b64
Create Date: 2026-12-21

Stage 3, step 2. Additive only: two nullable columns, each with a check on
its allowed values. Existing rows keep NULL ("ended normally").

* ``bookings.early_end_reason``: set when the agency ends a running trip
  early (client changed car, ended early, car fault, other).
* ``partner_trips.end_reason``: the same value copied onto the partner's
  trip. ``vehicle_fault`` means the last unfinished day earns only if at
  least 12 hours of it had passed.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "8e4b2d6f1a37"
down_revision: Union[str, Sequence[str], None] = "3c1f9a7d2b64"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

REASONS = "('vehicle_change', 'client_ended_early', 'vehicle_fault', 'other')"


def upgrade() -> None:
    op.add_column("bookings", sa.Column("early_end_reason", sa.String(length=30), nullable=True))
    op.create_check_constraint(
        "ck_bookings_early_end_reason",
        "bookings",
        f"early_end_reason IS NULL OR early_end_reason IN {REASONS}",
    )
    op.add_column("partner_trips", sa.Column("end_reason", sa.String(length=30), nullable=True))
    op.create_check_constraint(
        "ck_partner_trips_end_reason",
        "partner_trips",
        f"end_reason IS NULL OR end_reason IN {REASONS}",
    )


def downgrade() -> None:
    op.drop_constraint("ck_partner_trips_end_reason", "partner_trips", type_="check")
    op.drop_column("partner_trips", "end_reason")
    op.drop_constraint("ck_bookings_early_end_reason", "bookings", type_="check")
    op.drop_column("bookings", "early_end_reason")
