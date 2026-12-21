"""Cars get a body type and a seat count.

Both are nullable so existing cars keep working; new cars must have them
(enforced by the API) and older cars are filled in over time. The allowed
body types are checked in the database too.

Revision ID: f2b8d6c4a917
Revises: e7c3a9f1d245
"""
import sqlalchemy as sa
from alembic import op

revision = "f2b8d6c4a917"
down_revision = "e7c3a9f1d245"
branch_labels = None
depends_on = None

BODY_TYPES = (
    "hatchback", "sedan", "station_wagon", "mid_suv", "suv",
    "pickup", "van", "minibus", "coupe", "convertible",
)
MAX_SEATS = 60
TABLES = ("vehicles", "partner_car_submissions")


def upgrade() -> None:
    allowed = ", ".join(f"'{b}'" for b in BODY_TYPES)
    for table in TABLES:
        op.add_column(table, sa.Column("body_type", sa.String(30), nullable=True))
        op.add_column(table, sa.Column("seats", sa.Integer(), nullable=True))
        op.create_check_constraint(f"ck_{table}_body_type", table, f"body_type IS NULL OR body_type IN ({allowed})")
        op.create_check_constraint(f"ck_{table}_seats", table, f"seats IS NULL OR seats BETWEEN 1 AND {MAX_SEATS}")


def downgrade() -> None:
    for table in TABLES:
        op.drop_constraint(f"ck_{table}_seats", table, type_="check")
        op.drop_constraint(f"ck_{table}_body_type", table, type_="check")
        op.drop_column(table, "seats")
        op.drop_column(table, "body_type")
