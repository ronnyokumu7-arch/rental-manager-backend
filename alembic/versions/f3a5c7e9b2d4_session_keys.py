"""One key per sign-in, carried by its access tokens.

refresh_tokens.session_key / partner_refresh_tokens.session_key: the same random
key on every token of one sign-in (it is kept when a token is renewed). Access
tokens carry it as "sid", and each request checks that the sign-in is still
live, so signing out, removing a device or "sign out everywhere" takes effect
straight away instead of when the hour-long access token runs out.

Only new, empty columns and their indexes: no existing rows change, and both
tables keep their row security. Sign-ins from before this have no key; their
next renewal gives them one.

Revision ID: f3a5c7e9b2d4
Revises: a7c9e1b3d5f2
"""
import sqlalchemy as sa
from alembic import op

revision = "f3a5c7e9b2d4"
down_revision = "a7c9e1b3d5f2"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("refresh_tokens", sa.Column("session_key", sa.String(64), nullable=True))
    op.create_index("ix_refresh_tokens_session_key", "refresh_tokens", ["session_key"])
    op.add_column("partner_refresh_tokens", sa.Column("session_key", sa.String(64), nullable=True))
    op.create_index("ix_partner_refresh_tokens_session_key", "partner_refresh_tokens", ["session_key"])


def downgrade() -> None:
    op.drop_index("ix_partner_refresh_tokens_session_key", table_name="partner_refresh_tokens")
    op.drop_column("partner_refresh_tokens", "session_key")
    op.drop_index("ix_refresh_tokens_session_key", table_name="refresh_tokens")
    op.drop_column("refresh_tokens", "session_key")
