"""Documents sent through a client invite get their own owner type.

Until now, invite uploads were registered as owner_type 'client' with the
invite's id as owner_id. Invite ids and client ids are separate sequences, so
an invite could share a number with a real client: its uploads then replaced
that client's registry entries, and on submit that client's documents moved to
the new client. 'client_invite' keeps the two apart.

Additive only: the check constraint gains one allowed value. No rows change.

Revision ID: d4e6a8c0b2f1
Revises: c9f1a3e5b7d2
"""
from alembic import op

revision = "d4e6a8c0b2f1"
down_revision = "c9f1a3e5b7d2"
branch_labels = None
depends_on = None

CONSTRAINT = "ck_doc_registry_owner_type_valid"


def upgrade() -> None:
    op.drop_constraint(CONSTRAINT, "document_registry", type_="check")
    op.create_check_constraint(
        CONSTRAINT,
        "document_registry",
        "owner_type IN ('client', 'driver', 'client_invite')",
    )


def downgrade() -> None:
    # Rows still owned by an invite cannot exist under the old rule.
    op.execute("DELETE FROM document_registry WHERE owner_type = 'client_invite'")
    op.drop_constraint(CONSTRAINT, "document_registry", type_="check")
    op.create_check_constraint(
        CONSTRAINT,
        "document_registry",
        "owner_type IN ('client', 'driver')",
    )
