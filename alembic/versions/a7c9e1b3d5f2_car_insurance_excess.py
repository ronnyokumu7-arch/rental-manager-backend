"""Per-car insurance and excess, and the terms a contract was signed with.

- vehicles.insurance_company, insurance_cover, excess_amount, excess_percent:
  each car's own cover. The contract's Insurance Excess clause uses them.
- contracts.signed_terms / contract_versions.signed_terms: the deposit and
  insurance figures as they were when the client signed, so editing the car
  later never changes a signed contract.

Only new, empty columns: no existing rows change. Both tables already have
their row security.

Revision ID: a7c9e1b3d5f2
Revises: e2b4d6f8a1c3
"""
import sqlalchemy as sa
from alembic import op

revision = "a7c9e1b3d5f2"
down_revision = "e2b4d6f8a1c3"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("vehicles", sa.Column("insurance_company", sa.String(120), nullable=True))
    op.add_column("vehicles", sa.Column("insurance_cover", sa.String(40), nullable=True))
    op.add_column("vehicles", sa.Column("excess_amount", sa.Numeric(12, 2), nullable=True))
    op.add_column("vehicles", sa.Column("excess_percent", sa.Numeric(5, 2), nullable=True))
    op.create_check_constraint(
        "ck_vehicles_excess_amount_non_negative", "vehicles", "excess_amount IS NULL OR excess_amount >= 0"
    )
    op.create_check_constraint(
        "ck_vehicles_excess_percent_range", "vehicles",
        "excess_percent IS NULL OR (excess_percent > 0 AND excess_percent <= 100)",
    )
    op.add_column("contracts", sa.Column("signed_terms", sa.JSON(), nullable=True))
    op.add_column("contract_versions", sa.Column("signed_terms", sa.JSON(), nullable=True))


def downgrade() -> None:
    op.drop_column("contract_versions", "signed_terms")
    op.drop_column("contracts", "signed_terms")
    op.drop_constraint("ck_vehicles_excess_percent_range", "vehicles", type_="check")
    op.drop_constraint("ck_vehicles_excess_amount_non_negative", "vehicles", type_="check")
    op.drop_column("vehicles", "excess_percent")
    op.drop_column("vehicles", "excess_amount")
    op.drop_column("vehicles", "insurance_cover")
    op.drop_column("vehicles", "insurance_company")
