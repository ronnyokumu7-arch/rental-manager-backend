"""One-time email codes for the client portal (shared login link, email change).

client_login_codes:
- purpose 'login': tenant_id NULL; readable and writable by the system context
  only (the public login routes run the cross-agency lookup as system).
- purpose 'email_change': tenant_id set; the logged-in client's own agency
  context may read and write its rows.
Codes and login passes are stored as keyed hashes only.

Additive only: a new table. No existing rows change.

Revision ID: e7a9c1d3f5b2
Revises: d4e6a8c0b2f1
"""
import sqlalchemy as sa
from alembic import op

revision = "e7a9c1d3f5b2"
down_revision = "d4e6a8c0b2f1"
branch_labels = None
depends_on = None

TABLE = "client_login_codes"
ACCESS = "(app_is_system() OR (tenant_id IS NOT NULL AND tenant_id = app_current_tenant_id()))"


def upgrade() -> None:
    op.create_table(
        TABLE,
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("purpose", sa.String(length=20), nullable=False),
        sa.Column("challenge_id", sa.String(length=64), nullable=False),
        sa.Column("identifier_key", sa.String(length=64), nullable=True),
        sa.Column("client_ids", sa.JSON(), nullable=True),
        sa.Column("tenant_id", sa.Integer(), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=True),
        sa.Column("client_id", sa.Integer(), sa.ForeignKey("clients.id", ondelete="CASCADE"), nullable=True),
        sa.Column("email", sa.String(length=255), nullable=False),
        sa.Column("code_hash", sa.String(length=64), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("consumed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("ticket_hash", sa.String(length=64), nullable=True, unique=True),
        sa.Column("ticket_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("ticket_attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint("purpose IN ('login', 'email_change')", name="ck_client_login_codes_purpose"),
        sa.CheckConstraint(
            "(purpose = 'login' AND tenant_id IS NULL AND client_id IS NULL)"
            " OR (purpose = 'email_change' AND tenant_id IS NOT NULL AND client_id IS NOT NULL)",
            name="ck_client_login_codes_scope",
        ),
    )
    op.create_index("ix_client_login_codes_challenge_id", TABLE, ["challenge_id"])
    op.create_index("ix_client_login_codes_identifier_key", TABLE, ["identifier_key"])
    op.create_index("ix_client_login_codes_email", TABLE, ["email"])
    op.create_index("ix_client_login_codes_created", TABLE, ["created_at"])

    op.execute(f"ALTER TABLE {TABLE} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {TABLE} FORCE ROW LEVEL SECURITY")
    op.execute(
        f"CREATE POLICY client_login_codes_access ON {TABLE} "
        f"USING {ACCESS} WITH CHECK {ACCESS}"
    )


def downgrade() -> None:
    op.execute(f"DROP POLICY IF EXISTS client_login_codes_access ON {TABLE}")
    op.drop_table(TABLE)
