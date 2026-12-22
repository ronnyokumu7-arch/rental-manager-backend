"""Sign-in history for My Profile, and when a staff password last changed.

user_sign_ins / partner_sign_ins: one row per sign-in, or per wrong password or
code on a real account, so people can spot sign-ins that weren't them.
Staff rows follow the agency (like user_devices); partner rows are visible only
to that partner's own session and the system, never to the agency.

users.password_changed_at: shown on My Profile, and access tokens issued before
it stop working (as partners already have).

refresh_tokens.rotated_at: the 60-second grace for two tabs refreshing at once
now applies only to tokens replaced by a refresh, not to sessions that were
ended on purpose (as partners already have).

Additive only: two new tables and two new nullable columns. No existing rows change.

Revision ID: d7f9b1c3e5a8
Revises: c5e7a9b1d3f6
"""
import sqlalchemy as sa
from alembic import op

revision = "d7f9b1c3e5a8"
down_revision = "c5e7a9b1d3f6"
branch_labels = None
depends_on = None

STAFF = "user_sign_ins"
PARTNER = "partner_sign_ins"
STAFF_ACCESS = "(app_is_system() OR app_is_super_admin() OR (tenant_id = app_current_tenant_id()))"
PARTNER_OWN = (
    "(app_is_system() OR app_is_super_admin() OR ((app_current_partner_id() IS NOT NULL)"
    " AND (partner_id = app_current_partner_id()) AND (tenant_id = app_current_partner_tenant_id())))"
)
SYSTEM = "(app_is_system() OR app_is_super_admin())"


def _event_columns() -> list:
    return [
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("outcome", sa.String(length=20), nullable=False),
        sa.Column("method", sa.String(length=20), nullable=True),
        sa.Column("label", sa.String(length=100), nullable=False),
        sa.Column("ip", sa.String(length=45), nullable=True),
    ]


def upgrade() -> None:
    op.add_column("users", sa.Column("password_changed_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("refresh_tokens", sa.Column("rotated_at", sa.DateTime(timezone=True), nullable=True))

    op.create_table(
        STAFF,
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("tenant_id", sa.Integer(), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=True),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        *_event_columns(),
    )
    op.create_index("ix_user_sign_ins_tenant_id", STAFF, ["tenant_id"])
    op.create_index("ix_user_sign_ins_user_created", STAFF, ["user_id", "created_at"])
    op.execute(f"ALTER TABLE {STAFF} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {STAFF} FORCE ROW LEVEL SECURITY")
    op.execute(f"CREATE POLICY tenant_isolation ON {STAFF} USING {STAFF_ACCESS} WITH CHECK {STAFF_ACCESS}")

    op.create_table(
        PARTNER,
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("tenant_id", sa.Integer(), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("partner_id", sa.Integer(), sa.ForeignKey("partners.id", ondelete="CASCADE"), nullable=False),
        *_event_columns(),
    )
    op.create_index("ix_partner_sign_ins_partner_created", PARTNER, ["partner_id", "created_at"])
    op.execute(f"ALTER TABLE {PARTNER} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {PARTNER} FORCE ROW LEVEL SECURITY")
    op.execute(f"CREATE POLICY partner_sign_ins_read ON {PARTNER} FOR SELECT USING {PARTNER_OWN}")
    op.execute(f"CREATE POLICY partner_sign_ins_insert ON {PARTNER} FOR INSERT WITH CHECK {PARTNER_OWN}")
    op.execute(f"CREATE POLICY partner_sign_ins_delete ON {PARTNER} FOR DELETE USING {SYSTEM}")


def downgrade() -> None:
    op.execute(f"DROP POLICY IF EXISTS partner_sign_ins_delete ON {PARTNER}")
    op.execute(f"DROP POLICY IF EXISTS partner_sign_ins_insert ON {PARTNER}")
    op.execute(f"DROP POLICY IF EXISTS partner_sign_ins_read ON {PARTNER}")
    op.drop_table(PARTNER)
    op.execute(f"DROP POLICY IF EXISTS tenant_isolation ON {STAFF}")
    op.drop_table(STAFF)
    op.drop_column("refresh_tokens", "rotated_at")
    op.drop_column("users", "password_changed_at")
