"""Partner car submissions: an owner offers a new car, the agency reviews it.

Who may do what (row-level security, plus a trigger for partner edits):
- read: agency users and the owning partner.
- insert: only the owning partner, only as a fresh draft.
- update: agency users review; the owning partner may edit a draft or a car
  sent back for changes, send it for review, or withdraw it before a decision.
  They can never approve it, write the agency's note or link a fleet car
  (partner_car_submissions_partner_guard).
- delete: system / super admin only.

Also ties partner_time_off and the new table to one agency with composite
foreign keys, like the other partner tables.

Revision ID: a8d4e2f61c37
Revises: f3c9a1e7b265
"""
import sqlalchemy as sa
from alembic import op

revision = "a8d4e2f61c37"
down_revision = "f3c9a1e7b265"
branch_labels = None
depends_on = None

PRIVILEGED = "(app_is_system() OR app_is_super_admin())"
AGENCY_USER = "(app_current_user_id() IS NOT NULL AND tenant_id = app_current_tenant_id())"
OWNING_PARTNER = (
    "(app_current_partner_id() IS NOT NULL"
    " AND partner_id = app_current_partner_id()"
    " AND tenant_id = app_current_partner_tenant_id())"
)
NEW_PARTNER_DRAFT = (
    f"({OWNING_PARTNER} AND status = 'draft' AND agency_note IS NULL AND submitted_at IS NULL"
    " AND decided_at IS NULL AND decided_by IS NULL AND vehicle_id IS NULL)"
)

SAME_AGENCY = (
    ("partner_car_submissions", ("partner_id", "tenant_id"), "partners", ("id", "tenant_id"),
     "fk_partner_car_submissions_partner_same_agency"),
    ("partner_car_submissions", ("vehicle_id", "tenant_id"), "vehicles", ("id", "tenant_id"),
     "fk_partner_car_submissions_vehicle_same_agency"),
    ("partner_time_off", ("partner_id", "tenant_id"), "partners", ("id", "tenant_id"),
     "fk_partner_time_off_partner_same_agency"),
    ("partner_time_off", ("vehicle_id", "tenant_id"), "vehicles", ("id", "tenant_id"),
     "fk_partner_time_off_vehicle_same_agency"),
)


def upgrade() -> None:
    op.create_table(
        "partner_car_submissions",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("tenant_id", sa.Integer(), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("partner_id", sa.Integer(), sa.ForeignKey("partners.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("status", sa.String(20), nullable=False, server_default="draft"),
        sa.Column("make", sa.String(100), nullable=False),
        sa.Column("model", sa.String(100), nullable=False),
        sa.Column("year", sa.Integer(), nullable=False),
        sa.Column("plate_number", sa.String(50), nullable=False),
        sa.Column("current_mileage", sa.Integer(), nullable=True),
        sa.Column("insurance_number", sa.String(100), nullable=True),
        sa.Column("insurance_expiry", sa.Date(), nullable=True),
        sa.Column("insurance_doc", sa.String(500), nullable=True),
        sa.Column("inspection_doc", sa.String(500), nullable=True),
        sa.Column("features", sa.JSON(), nullable=False, server_default="[]"),
        sa.Column("partner_note", sa.String(500), nullable=True),
        sa.Column("agency_note", sa.String(500), nullable=True),
        sa.Column("submitted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("decided_by", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("vehicle_id", sa.Integer(), sa.ForeignKey("vehicles.id", ondelete="RESTRICT"), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("created_by", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.CheckConstraint(
            "status IN ('draft', 'submitted', 'changes_requested', 'approved', 'declined', 'withdrawn')",
            name="ck_partner_car_submissions_status",
        ),
        sa.CheckConstraint("year >= 1900", name="ck_partner_car_submissions_year"),
        sa.CheckConstraint("current_mileage IS NULL OR current_mileage >= 0", name="ck_partner_car_submissions_mileage"),
        sa.CheckConstraint("(status = 'approved') = (vehicle_id IS NOT NULL)", name="ck_partner_car_submissions_vehicle"),
    )
    op.create_index("ix_partner_car_submissions_partner", "partner_car_submissions", ["tenant_id", "partner_id", "created_at"])
    op.create_index("ix_partner_car_submissions_status", "partner_car_submissions", ["tenant_id", "status"])
    op.create_index("ix_partner_car_submissions_created_by", "partner_car_submissions", ["created_by"])
    op.create_index("ix_partner_car_submissions_decided_by", "partner_car_submissions", ["decided_by"])
    op.create_index("ix_partner_car_submissions_vehicle", "partner_car_submissions", ["vehicle_id"])

    for table, columns, ref_table, ref_columns, name in SAME_AGENCY:
        op.create_foreign_key(name, table, ref_table, list(columns), list(ref_columns), ondelete="RESTRICT")

    op.execute("ALTER TABLE partner_car_submissions ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE partner_car_submissions FORCE ROW LEVEL SECURITY")
    op.execute(
        f"CREATE POLICY partner_car_submissions_read ON partner_car_submissions FOR SELECT "
        f"USING ({PRIVILEGED} OR {AGENCY_USER} OR {OWNING_PARTNER})"
    )
    op.execute(
        f"CREATE POLICY partner_car_submissions_insert ON partner_car_submissions FOR INSERT "
        f"WITH CHECK ({PRIVILEGED} OR {NEW_PARTNER_DRAFT})"
    )
    op.execute(
        f"CREATE POLICY partner_car_submissions_update ON partner_car_submissions FOR UPDATE "
        f"USING ({PRIVILEGED} OR {AGENCY_USER} OR {OWNING_PARTNER}) "
        f"WITH CHECK ({PRIVILEGED} OR {AGENCY_USER} OR {OWNING_PARTNER})"
    )
    op.execute(
        f"CREATE POLICY partner_car_submissions_delete ON partner_car_submissions FOR DELETE USING ({PRIVILEGED})"
    )

    op.execute(
        """
        CREATE FUNCTION partner_car_submissions_partner_guard() RETURNS trigger
        LANGUAGE plpgsql AS $$
        DECLARE
            fixed text[] := ARRAY['id', 'tenant_id', 'partner_id', 'agency_note', 'decided_at',
                                  'decided_by', 'vehicle_id', 'created_at', 'created_by'];
            editable boolean;
            withdrawing boolean;
        BEGIN
            IF app_current_partner_id() IS NULL THEN
                RETURN NEW;
            END IF;
            -- Draft or sent back: edit the car, stay put, send for review, or withdraw.
            editable := OLD.status IN ('draft', 'changes_requested')
                AND NEW.status IN (OLD.status, 'submitted', 'withdrawn')
                AND (SELECT jsonb_object_agg(k, to_jsonb(NEW) -> k) FROM unnest(fixed) k)
                    IS NOT DISTINCT FROM (SELECT jsonb_object_agg(k, to_jsonb(OLD) -> k) FROM unnest(fixed) k);
            -- Under review: only withdraw, nothing else.
            withdrawing := OLD.status = 'submitted' AND NEW.status = 'withdrawn'
                AND (to_jsonb(NEW) - ARRAY['status', 'updated_at'])
                    IS NOT DISTINCT FROM (to_jsonb(OLD) - ARRAY['status', 'updated_at']);
            IF NOT (editable OR withdrawing) THEN
                RAISE EXCEPTION 'A partner may only edit, send or withdraw their own car before a decision'
                    USING ERRCODE = '42501';
            END IF;
            RETURN NEW;
        END $$;
        """
    )
    op.execute(
        "CREATE TRIGGER partner_car_submissions_partner_guard BEFORE UPDATE ON partner_car_submissions "
        "FOR EACH ROW EXECUTE FUNCTION partner_car_submissions_partner_guard()"
    )


def downgrade() -> None:
    for table, _c, _rt, _rc, name in reversed(SAME_AGENCY):
        if table == "partner_time_off":
            op.drop_constraint(name, table, type_="foreignkey")
    op.execute("DROP TABLE IF EXISTS partner_car_submissions")
    op.execute("DROP FUNCTION IF EXISTS partner_car_submissions_partner_guard()")
