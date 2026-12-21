"""Partner cars can be assigned before the partnership is signed.

A car assigned before the contract is signed has no agreement yet
(agreement_id NULL). It shows in the contract with its rate, but it earns
nothing until both sides have signed: trips only earn when the car's
assignment belongs to a live partnership.

Until now the "same agency" rule for an assignment's partner was enforced
through the agreement link. With agreement_id NULL that link is skipped, so a
direct (partner_id, tenant_id) guard is added. Existing rows all have an
agreement from the same agency, so adding it cannot fail.

Revision ID: e7c3a9f1d245
Revises: d4f8b2a6c193
"""
from alembic import op

revision = "e7c3a9f1d245"
down_revision = "d4f8b2a6c193"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_foreign_key(
        "fk_partner_assignments_partner_same_agency",
        "partner_vehicle_assignments",
        "partners",
        ["partner_id", "tenant_id"],
        ["id", "tenant_id"],
        ondelete="RESTRICT",
    )
    op.alter_column("partner_vehicle_assignments", "agreement_id", nullable=True)


def downgrade() -> None:
    # Fails on purpose while any car is still waiting for a contract:
    # take those cars back (or sign their contract) before downgrading.
    op.alter_column("partner_vehicle_assignments", "agreement_id", nullable=False)
    op.drop_constraint(
        "fk_partner_assignments_partner_same_agency", "partner_vehicle_assignments", type_="foreignkey"
    )
