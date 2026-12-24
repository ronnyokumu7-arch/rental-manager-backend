"""Client portal sign-out that works on every device, and "forgot password".

clients.sessions_valid_from: portal passes issued before this time are refused.
It is set when a client signs out, changes their password or sets up their
account, so a copied or forgotten pass stops working straight away instead of
running on for up to an hour.

clients.password_reset_token_hash / password_reset_expires_at: the client
portal's "forgot password" link (only a hash of the token is kept, 1 hour).

Only new, empty columns: no existing rows change, the table keeps its row
security, and clients signed in now stay signed in.

Revision ID: c2e4a6b8d0f1
Revises: f3a5c7e9b2d4
"""
import sqlalchemy as sa
from alembic import op

revision = "c2e4a6b8d0f1"
down_revision = "f3a5c7e9b2d4"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("clients", sa.Column("sessions_valid_from", sa.DateTime(timezone=True), nullable=True))
    op.add_column("clients", sa.Column("password_reset_token_hash", sa.String(128), nullable=True))
    op.add_column("clients", sa.Column("password_reset_expires_at", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    op.drop_column("clients", "password_reset_expires_at")
    op.drop_column("clients", "password_reset_token_hash")
    op.drop_column("clients", "sessions_valid_from")
