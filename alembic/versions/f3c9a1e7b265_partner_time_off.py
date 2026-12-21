"""Partner time off: owners ask for days when their car is kept free.

Who may do what (row-level security, plus a trigger for partner edits):
- read: the agency (any session carrying its tenant, so every booking path can
  see approved time off and refuse clashing bookings), and the owning partner.
- insert: only the owning partner, only as a fresh 'pending' request, only for
  a car that is theirs.
- update: agency users decide; the owning partner may only cancel their own
  pending request (enforced by partner_time_off_partner_guard).
- delete: system / super admin only. Requests are history, never deleted.

Revision ID: f3c9a1e7b265
Revises: e5b2c8d4a913
"""
import sqlalchemy as sa
from alembic import op

revision = "f3c9a1e7b265"
down_revision = "e5b2c8d4a913"
branch_labels = None
depends_on = None

PRIVILEGED = "(app_is_system() OR app_is_super_admin())"
AGENCY_CONTEXT = "(app_current_tenant_id() IS NOT NULL AND tenant_id = app_current_tenant_id())"
AGENCY_USER = "(app_current_user_id() IS NOT NULL AND tenant_id = app_current_tenant_id())"
OWNING_PARTNER = (
    "(app_current_partner_id() IS NOT NULL"
    " AND partner_id = app_current_partner_id()"
    " AND tenant_id = app_current_partner_tenant_id())"
)
NEW_PARTNER_REQUEST = (
    f"({OWNING_PARTNER}"
    " AND status = 'pending' AND decided_at IS NULL AND decided_by IS NULL AND agency_note IS NULL"
    " AND vehicle_id IN (SELECT v.id FROM vehicles v"
    "   WHERE v.partner_id = app_current_partner_id() AND v.tenant_id = app_current_partner_tenant_id()))"
)


def upgrade() -> None:
    op.create_table(
        "partner_time_off",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("tenant_id", sa.Integer(), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("partner_id", sa.Integer(), sa.ForeignKey("partners.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("vehicle_id", sa.Integer(), sa.ForeignKey("vehicles.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("kind", sa.String(20), nullable=False),
        sa.Column("starts_on", sa.Date(), nullable=False),
        sa.Column("ends_on", sa.Date(), nullable=False),
        sa.Column("partner_note", sa.String(500), nullable=True),
        sa.Column("status", sa.String(20), nullable=False, server_default="pending"),
        sa.Column("agency_note", sa.String(500), nullable=True),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("decided_by", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("created_by", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.CheckConstraint("kind IN ('personal', 'service')", name="ck_partner_time_off_kind"),
        sa.CheckConstraint("status IN ('pending', 'approved', 'declined', 'cancelled')", name="ck_partner_time_off_status"),
        sa.CheckConstraint("ends_on >= starts_on", name="ck_partner_time_off_dates"),
    )
    op.create_index(
        "ix_partner_time_off_vehicle_dates", "partner_time_off",
        ["tenant_id", "vehicle_id", "status", "starts_on", "ends_on"],
    )
    op.create_index("ix_partner_time_off_partner", "partner_time_off", ["tenant_id", "partner_id", "created_at"])
    op.create_index("ix_partner_time_off_created_by", "partner_time_off", ["created_by"])

    op.execute("ALTER TABLE partner_time_off ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE partner_time_off FORCE ROW LEVEL SECURITY")
    op.execute(
        f"CREATE POLICY partner_time_off_read ON partner_time_off FOR SELECT "
        f"USING ({PRIVILEGED} OR {AGENCY_CONTEXT} OR {OWNING_PARTNER})"
    )
    op.execute(
        f"CREATE POLICY partner_time_off_insert ON partner_time_off FOR INSERT "
        f"WITH CHECK ({PRIVILEGED} OR {NEW_PARTNER_REQUEST})"
    )
    op.execute(
        f"CREATE POLICY partner_time_off_update ON partner_time_off FOR UPDATE "
        f"USING ({PRIVILEGED} OR {AGENCY_USER} OR {OWNING_PARTNER}) "
        f"WITH CHECK ({PRIVILEGED} OR {AGENCY_USER} OR {OWNING_PARTNER})"
    )
    op.execute(f"CREATE POLICY partner_time_off_delete ON partner_time_off FOR DELETE USING ({PRIVILEGED})")

    # A partner session may only move its own request from pending to cancelled.
    op.execute(
        """
        CREATE FUNCTION partner_time_off_partner_guard() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF app_current_partner_id() IS NOT NULL AND NOT (
                OLD.status = 'pending' AND NEW.status = 'cancelled'
                AND (to_jsonb(NEW) - ARRAY['status', 'updated_at'])
                    IS NOT DISTINCT FROM (to_jsonb(OLD) - ARRAY['status', 'updated_at'])
            ) THEN
                RAISE EXCEPTION 'A partner may only cancel their own pending time-off request'
                    USING ERRCODE = '42501';
            END IF;
            RETURN NEW;
        END $$;
        """
    )
    op.execute(
        "CREATE TRIGGER partner_time_off_partner_guard BEFORE UPDATE ON partner_time_off "
        "FOR EACH ROW EXECUTE FUNCTION partner_time_off_partner_guard()"
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS partner_time_off")
    op.execute("DROP FUNCTION IF EXISTS partner_time_off_partner_guard()")
