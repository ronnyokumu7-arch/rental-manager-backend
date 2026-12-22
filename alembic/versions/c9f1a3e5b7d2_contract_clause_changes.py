"""Suggested changes to a contract's wording, and earlier versions of a contract.

partner_contract_changes: one suggested change (edit, add or remove a section).
- read: the agency, and the partner the change belongs to.
- insert: agency users; the owning partner only as a fresh 'open' suggestion on
  their own digital contract that is out for signature or signed, for the
  version they are reading (no answers, nothing applied).
- update: agency users only (they answer). Partners never change a row.
- delete: system / super admin only.
- every row must belong to a contract of the same agency and partner
  (partner_contract_changes_same_contract).

partner_contract_versions: a copy of each earlier version, kept when the agency
sends a contract again. Read by the agency and the owning partner; written by
agency users; never changed afterwards.

partner_contracts.version: 1 when first sent, +1 each time it is sent again.

Revision ID: c9f1a3e5b7d2
Revises: b8e2d4f6a1c3
"""
import sqlalchemy as sa
from alembic import op

revision = "c9f1a3e5b7d2"
down_revision = "b8e2d4f6a1c3"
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
NEW_PARTNER_SUGGESTION = (
    f"({OWNING_PARTNER}"
    " AND proposed_by = 'partner' AND status = 'open'"
    " AND answer IS NULL AND answered_by IS NULL AND answered_at IS NULL"
    " AND replaced_by_id IS NULL AND applied_version IS NULL AND applied_in_id IS NULL"
    " AND created_by IS NULL"
    " AND EXISTS (SELECT 1 FROM partner_contracts c"
    "   WHERE c.id = contract_id AND c.partner_id = app_current_partner_id()"
    "   AND c.tenant_id = app_current_partner_tenant_id()"
    "   AND c.kind = 'contract' AND c.method = 'digital'"
    "   AND c.status IN ('sent', 'signed') AND c.version = round))"
)

AUDIT = lambda: [  # noqa: E731
    sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    sa.Column("created_by", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
]


def upgrade() -> None:
    op.add_column(
        "partner_contracts", sa.Column("version", sa.SmallInteger(), nullable=False, server_default="1")
    )
    op.create_check_constraint("ck_partner_contracts_version", "partner_contracts", "version >= 1")

    op.create_table(
        "partner_contract_changes",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("tenant_id", sa.Integer(), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("partner_id", sa.Integer(), sa.ForeignKey("partners.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("contract_id", sa.Integer(), sa.ForeignKey("partner_contracts.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("proposed_by", sa.String(10), nullable=False),
        sa.Column("action", sa.String(10), nullable=False),
        sa.Column("clause_ref", sa.String(60), nullable=True),
        sa.Column("old_title", sa.String(200), nullable=True),
        sa.Column("old_content", sa.Text(), nullable=True),
        sa.Column("new_title", sa.String(200), nullable=True),
        sa.Column("new_content", sa.Text(), nullable=True),
        sa.Column("reason", sa.String(1000), nullable=True),
        sa.Column("round", sa.SmallInteger(), nullable=False, server_default="1"),
        sa.Column("status", sa.String(12), nullable=False),
        sa.Column("answer", sa.String(1000), nullable=True),
        sa.Column("answered_by", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("answered_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "replaced_by_id", sa.Integer(), sa.ForeignKey("partner_contract_changes.id", ondelete="RESTRICT"), nullable=True
        ),
        sa.Column("applied_version", sa.SmallInteger(), nullable=True),
        sa.Column("applied_in_id", sa.Integer(), sa.ForeignKey("partner_contracts.id", ondelete="RESTRICT"), nullable=True),
        *AUDIT(),
        sa.CheckConstraint("proposed_by IN ('partner', 'agency')", name="ck_partner_contract_changes_by"),
        sa.CheckConstraint("action IN ('edit', 'add', 'remove')", name="ck_partner_contract_changes_action"),
        sa.CheckConstraint(
            "status IN ('open', 'accepted', 'declined', 'countered', 'withdrawn')",
            name="ck_partner_contract_changes_status",
        ),
        sa.CheckConstraint(
            "(action = 'add' AND clause_ref IS NULL AND new_title IS NOT NULL AND new_content IS NOT NULL)"
            " OR (action = 'edit' AND clause_ref IS NOT NULL AND old_title IS NOT NULL"
            "     AND new_title IS NOT NULL AND new_content IS NOT NULL)"
            " OR (action = 'remove' AND clause_ref IS NOT NULL AND old_title IS NOT NULL"
            "     AND new_title IS NULL AND new_content IS NULL)",
            name="ck_partner_contract_changes_shape",
        ),
        sa.CheckConstraint(
            "proposed_by = 'partner' OR status IN ('accepted', 'withdrawn')",
            name="ck_partner_contract_changes_agency_status",
        ),
        sa.CheckConstraint(
            "(status = 'countered') = (replaced_by_id IS NOT NULL)", name="ck_partner_contract_changes_countered"
        ),
    )
    op.create_index("ix_partner_contract_changes_contract", "partner_contract_changes", ["tenant_id", "contract_id", "id"])
    op.create_index("ix_partner_contract_changes_partner", "partner_contract_changes", ["tenant_id", "partner_id", "status"])
    for column in ("answered_by", "created_by", "replaced_by_id", "applied_in_id", "partner_id"):
        op.create_index(f"ix_partner_contract_changes_{column}", "partner_contract_changes", [column])

    op.create_table(
        "partner_contract_versions",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("tenant_id", sa.Integer(), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("partner_id", sa.Integer(), sa.ForeignKey("partners.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("contract_id", sa.Integer(), sa.ForeignKey("partner_contracts.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("version", sa.SmallInteger(), nullable=False),
        sa.Column("terms", sa.JSON(), nullable=False),
        sa.Column("terms_hash", sa.String(64), nullable=False),
        sa.Column("sent_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("sent_by", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        *AUDIT(),
    )
    op.create_index("uq_partner_contract_versions", "partner_contract_versions", ["contract_id", "version"], unique=True)
    op.create_index("ix_partner_contract_versions_tenant", "partner_contract_versions", ["tenant_id", "partner_id"])
    for column in ("sent_by", "created_by", "partner_id"):
        op.create_index(f"ix_partner_contract_versions_{column}", "partner_contract_versions", [column])

    # ── Who may do what ──────────────────────────────────────────────────────
    table = "partner_contract_changes"
    op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
    op.execute(f"CREATE POLICY {table}_read ON {table} FOR SELECT USING ({PRIVILEGED} OR {AGENCY_CONTEXT} OR {OWNING_PARTNER})")
    op.execute(
        f"CREATE POLICY {table}_insert ON {table} FOR INSERT "
        f"WITH CHECK ({PRIVILEGED} OR {AGENCY_USER} OR {NEW_PARTNER_SUGGESTION})"
    )
    op.execute(
        f"CREATE POLICY {table}_update ON {table} FOR UPDATE "
        f"USING ({PRIVILEGED} OR {AGENCY_USER}) WITH CHECK ({PRIVILEGED} OR {AGENCY_USER})"
    )
    op.execute(f"CREATE POLICY {table}_delete ON {table} FOR DELETE USING ({PRIVILEGED})")

    table = "partner_contract_versions"
    op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
    op.execute(f"CREATE POLICY {table}_read ON {table} FOR SELECT USING ({PRIVILEGED} OR {AGENCY_CONTEXT} OR {OWNING_PARTNER})")
    op.execute(f"CREATE POLICY {table}_insert ON {table} FOR INSERT WITH CHECK ({PRIVILEGED} OR {AGENCY_USER})")
    op.execute(f"CREATE POLICY {table}_update ON {table} FOR UPDATE USING ({PRIVILEGED}) WITH CHECK ({PRIVILEGED})")
    op.execute(f"CREATE POLICY {table}_delete ON {table} FOR DELETE USING ({PRIVILEGED})")

    # A change and a version always belong to a contract of the same agency and partner,
    # and a change's counter-answer and add-on belong to that partner too.
    op.execute(
        """
        CREATE FUNCTION partner_contract_changes_same_contract() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF NOT EXISTS (SELECT 1 FROM partner_contracts c
                           WHERE c.id = NEW.contract_id AND c.tenant_id = NEW.tenant_id
                             AND c.partner_id = NEW.partner_id AND c.kind = 'contract') THEN
                RAISE EXCEPTION 'A contract change must belong to a contract of the same partner'
                    USING ERRCODE = '42501';
            END IF;
            IF NEW.applied_in_id IS NOT NULL AND NOT EXISTS (
                SELECT 1 FROM partner_contracts c
                WHERE c.id = NEW.applied_in_id AND c.tenant_id = NEW.tenant_id AND c.partner_id = NEW.partner_id) THEN
                RAISE EXCEPTION 'A contract change can only apply through that partner''s own documents'
                    USING ERRCODE = '42501';
            END IF;
            IF NEW.replaced_by_id IS NOT NULL AND NOT EXISTS (
                SELECT 1 FROM partner_contract_changes r
                WHERE r.id = NEW.replaced_by_id AND r.contract_id = NEW.contract_id AND r.tenant_id = NEW.tenant_id) THEN
                RAISE EXCEPTION 'A reply must belong to the same contract' USING ERRCODE = '42501';
            END IF;
            IF TG_OP = 'UPDATE' AND (
                NEW.tenant_id, NEW.partner_id, NEW.contract_id, NEW.proposed_by, NEW.action, NEW.clause_ref,
                NEW.old_title, NEW.old_content, NEW.new_title, NEW.new_content, NEW.reason, NEW.round
            ) IS DISTINCT FROM (
                OLD.tenant_id, OLD.partner_id, OLD.contract_id, OLD.proposed_by, OLD.action, OLD.clause_ref,
                OLD.old_title, OLD.old_content, OLD.new_title, OLD.new_content, OLD.reason, OLD.round
            ) THEN
                RAISE EXCEPTION 'A suggested change can be answered, not rewritten' USING ERRCODE = '42501';
            END IF;
            IF TG_OP = 'UPDATE' AND OLD.applied_in_id IS NOT NULL THEN
                RAISE EXCEPTION 'A change in a signed add-on is final' USING ERRCODE = '42501';
            END IF;
            RETURN NEW;
        END $$;
        """
    )
    op.execute(
        "CREATE TRIGGER partner_contract_changes_same_contract BEFORE INSERT OR UPDATE ON partner_contract_changes "
        "FOR EACH ROW EXECUTE FUNCTION partner_contract_changes_same_contract()"
    )
    op.execute(
        """
        CREATE FUNCTION partner_contract_versions_same_contract() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF NOT EXISTS (SELECT 1 FROM partner_contracts c
                           WHERE c.id = NEW.contract_id AND c.tenant_id = NEW.tenant_id
                             AND c.partner_id = NEW.partner_id) THEN
                RAISE EXCEPTION 'A contract version must belong to a contract of the same partner'
                    USING ERRCODE = '42501';
            END IF;
            RETURN NEW;
        END $$;
        """
    )
    op.execute(
        "CREATE TRIGGER partner_contract_versions_same_contract BEFORE INSERT OR UPDATE ON partner_contract_versions "
        "FOR EACH ROW EXECUTE FUNCTION partner_contract_versions_same_contract()"
    )


def downgrade() -> None:
    op.execute("SELECT set_config('app.is_system', 'true', true)")
    # Fails on purpose while suggestions or earlier versions exist: they must not be lost.
    op.execute(
        "DO $$ BEGIN IF EXISTS (SELECT 1 FROM partner_contract_changes)"
        " OR EXISTS (SELECT 1 FROM partner_contract_versions)"
        " OR EXISTS (SELECT 1 FROM partner_contracts WHERE version > 1) THEN "
        "RAISE EXCEPTION 'Contract changes or versions exist; refusing to drop them'; END IF; END $$"
    )
    op.execute("DROP TABLE partner_contract_versions")
    op.execute("DROP TABLE partner_contract_changes")
    op.execute("DROP FUNCTION IF EXISTS partner_contract_versions_same_contract()")
    op.execute("DROP FUNCTION IF EXISTS partner_contract_changes_same_contract()")
    op.drop_constraint("ck_partner_contracts_version", "partner_contracts", type_="check")
    op.drop_column("partner_contracts", "version")
