"""Invited clients: an invite makes a client row straight away.

Adds:
- clients.is_invited: true while the person hasn't filled in the link yet
  (the row shows as "Invited" and can't be booked or vetted).
- clients.invite_expires_at: when their link stops working (shown on the row;
  the row is deleted 7 days after this if they never filled it in).
- client_invites.client_id: the Invited row a link belongs to. Deleting that
  row deletes its links too.

Nothing existing changes: every current client gets is_invited = false.
Downgrade removes the three columns (Invited rows become plain pending
clients, so delete them first if that matters).

Revision ID: b8d0f2a4c6e9
Revises: a7e2c9f4b1d6
Create Date: 2027-01-01
"""
import sqlalchemy as sa
from alembic import op

revision = "b8d0f2a4c6e9"
down_revision = "a7e2c9f4b1d6"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "clients",
        sa.Column("is_invited", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.add_column("clients", sa.Column("invite_expires_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("client_invites", sa.Column("client_id", sa.Integer(), nullable=True))
    op.create_foreign_key(
        "fk_client_invites_client_id",
        "client_invites",
        "clients",
        ["client_id"],
        ["id"],
        ondelete="CASCADE",
    )
    op.create_index("ix_client_invites_client_id", "client_invites", ["client_id"])


def downgrade() -> None:
    op.drop_index("ix_client_invites_client_id", table_name="client_invites")
    op.drop_constraint("fk_client_invites_client_id", "client_invites", type_="foreignkey")
    op.drop_column("client_invites", "client_id")
    op.drop_column("clients", "invite_expires_at")
    op.drop_column("clients", "is_invited")
