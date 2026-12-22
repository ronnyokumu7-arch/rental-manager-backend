"""Contract add-ons: new cars and rate changes after signing, and take-back notices.

partner_contracts gets a ``kind``:
- contract: the partnership contract (as before).
- addendum: an add-on to a signed contract. New cars and new daily rates wait
  until the partner signs it (or the agency uploads a signed paper copy).
- notice: a record for the partner, e.g. a car taken back. Nobody signs it.
``parent_id`` points an add-on or notice at the contract it belongs to (same
partner, same agency, enforced by a composite foreign key).

partner_vehicle_assignments gets ``proposed_daily_rate``: a new rate waiting
for the partner's signature. The car keeps earning at its current rate until
the add-on is signed.

Revision ID: a3c7e9b1d540
Revises: f2b8d6c4a917
"""
import sqlalchemy as sa
from alembic import op

revision = "a3c7e9b1d540"
down_revision = "f2b8d6c4a917"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "partner_contracts",
        sa.Column("kind", sa.String(20), nullable=False, server_default="contract"),
    )
    op.add_column("partner_contracts", sa.Column("parent_id", sa.Integer(), nullable=True))
    op.create_check_constraint(
        "ck_partner_contracts_kind", "partner_contracts", "kind IN ('contract', 'addendum', 'notice')"
    )
    op.create_check_constraint(
        "ck_partner_contracts_parent",
        "partner_contracts",
        "(kind = 'contract') = (parent_id IS NULL)",
    )
    # A notice is a record, never sent for signature: it is born signed, digitally.
    op.create_check_constraint(
        "ck_partner_contracts_notice",
        "partner_contracts",
        "kind <> 'notice' OR (method = 'digital' AND status = 'signed')",
    )
    op.drop_constraint("ck_partner_contracts_partner_signed", "partner_contracts", type_="check")
    op.create_check_constraint(
        "ck_partner_contracts_partner_signed",
        "partner_contracts",
        "method = 'paper' OR kind = 'notice' OR status NOT IN ('partner_signed', 'signed') OR partner_signed_at IS NOT NULL",
    )
    op.create_unique_constraint(
        "uq_partner_contracts_id_partner_tenant", "partner_contracts", ["id", "partner_id", "tenant_id"]
    )
    op.create_foreign_key(
        "fk_partner_contracts_parent_same_partner",
        "partner_contracts",
        "partner_contracts",
        ["parent_id", "partner_id", "tenant_id"],
        ["id", "partner_id", "tenant_id"],
        ondelete="RESTRICT",
    )
    op.create_index("ix_partner_contracts_parent", "partner_contracts", ["parent_id"])

    op.add_column(
        "partner_vehicle_assignments", sa.Column("proposed_daily_rate", sa.Numeric(10, 2), nullable=True)
    )
    op.create_check_constraint(
        "ck_partner_assignments_proposed_rate_positive",
        "partner_vehicle_assignments",
        "proposed_daily_rate IS NULL OR proposed_daily_rate > 0",
    )


def downgrade() -> None:
    # Data checks and fixes below must see every row, not just one agency's (RLS).
    op.execute("SELECT set_config('app.is_system', 'true', true)")
    # Fails on purpose while add-ons or notices exist: their history must not be lost.
    op.execute(
        "DO $$ BEGIN IF EXISTS (SELECT 1 FROM partner_contracts WHERE kind <> 'contract') THEN "
        "RAISE EXCEPTION 'Contract add-ons or notices exist; refusing to drop them'; END IF; END $$"
    )
    op.drop_constraint("ck_partner_assignments_proposed_rate_positive", "partner_vehicle_assignments", type_="check")
    op.drop_column("partner_vehicle_assignments", "proposed_daily_rate")
    op.drop_index("ix_partner_contracts_parent", table_name="partner_contracts")
    op.drop_constraint("fk_partner_contracts_parent_same_partner", "partner_contracts", type_="foreignkey")
    op.drop_constraint("uq_partner_contracts_id_partner_tenant", "partner_contracts", type_="unique")
    op.drop_constraint("ck_partner_contracts_partner_signed", "partner_contracts", type_="check")
    op.create_check_constraint(
        "ck_partner_contracts_partner_signed",
        "partner_contracts",
        "method = 'paper' OR status NOT IN ('partner_signed', 'signed') OR partner_signed_at IS NOT NULL",
    )
    op.drop_constraint("ck_partner_contracts_notice", "partner_contracts", type_="check")
    op.drop_constraint("ck_partner_contracts_parent", "partner_contracts", type_="check")
    op.drop_constraint("ck_partner_contracts_kind", "partner_contracts", type_="check")
    op.drop_column("partner_contracts", "parent_id")
    op.drop_column("partner_contracts", "kind")
