"""Partner contracts: an editable template, and a contract per partnership.

Who may do what (row-level security, plus triggers):
- partner_contract_clauses (the agency's template): agency users only.
  Partners never read the template; they read the frozen copy in their contract.
- partner_contracts:
  - read: the agency, and the partner the contract belongs to.
  - insert / cancel / countersign: agency users.
  - the partner may only sign their own sent contract or ask for changes
    (partner_contracts_partner_guard).
  - once the partner has signed, the wording can never change, and a signed
    or cancelled contract never changes at all (partner_contracts_freeze).
  - delete: system / super admin only.

Existing signed copies attached to agreements become signed paper contracts,
so the record of every live partnership's contract is kept.

Revision ID: d4f8b2a6c193
Revises: b5e1f7c3d982
"""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "d4f8b2a6c193"
down_revision = "b5e1f7c3d982"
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

AUDIT = lambda: [  # noqa: E731
    sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    sa.Column("created_by", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
]


def _rls(table: str, *, read: str, write: str, delete: str = PRIVILEGED) -> None:
    op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
    op.execute(f"CREATE POLICY {table}_read ON {table} FOR SELECT USING ({read})")
    op.execute(f"CREATE POLICY {table}_insert ON {table} FOR INSERT WITH CHECK ({PRIVILEGED} OR {AGENCY_USER})")
    op.execute(f"CREATE POLICY {table}_update ON {table} FOR UPDATE USING ({write}) WITH CHECK ({write})")
    op.execute(f"CREATE POLICY {table}_delete ON {table} FOR DELETE USING ({delete})")


def upgrade() -> None:
    # ── The agency's template ───────────────────────────────────────────────
    op.create_table(
        "partner_contract_clauses",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("tenant_id", sa.Integer(), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("clause_key", sa.String(50), nullable=True),
        sa.Column("title", sa.String(200), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("display_order", sa.Integer(), nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default="true"),
        *AUDIT(),
    )
    op.create_index("ix_partner_contract_clauses_tenant", "partner_contract_clauses", ["tenant_id", "display_order"])
    op.create_index(
        "uq_partner_contract_clauses_key", "partner_contract_clauses", ["tenant_id", "clause_key"],
        unique=True, postgresql_where=sa.text("clause_key IS NOT NULL"),
    )
    _rls(
        "partner_contract_clauses",
        read=f"{PRIVILEGED} OR {AGENCY_USER}",
        write=f"{PRIVILEGED} OR {AGENCY_USER}",
        delete=f"{PRIVILEGED} OR {AGENCY_USER}",  # a template edit, not history
    )

    # ── Contracts ───────────────────────────────────────────────────────────
    op.create_table(
        "partner_contracts",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("tenant_id", sa.Integer(), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("partner_id", sa.Integer(), sa.ForeignKey("partners.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("method", sa.String(10), nullable=False),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("starts_on", sa.Date(), nullable=False),
        sa.Column("terms", postgresql.JSONB(), nullable=True),
        sa.Column("terms_hash", sa.String(64), nullable=True),
        sa.Column("document_url", sa.String(500), nullable=True),
        sa.Column("sent_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("sent_by", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("partner_note", sa.String(1000), nullable=True),
        sa.Column("changes_requested_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("partner_signed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("partner_signer_name", sa.String(255), nullable=True),
        sa.Column("partner_signature_url", sa.String(500), nullable=True),
        sa.Column("partner_sign_ip", sa.String(64), nullable=True),
        sa.Column("agency_signed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("agency_signed_by", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("agency_signer_name", sa.String(255), nullable=True),
        sa.Column("agency_signature_url", sa.String(500), nullable=True),
        sa.Column("agreement_id", sa.Integer(), sa.ForeignKey("partner_agreements.id", ondelete="RESTRICT"), nullable=True),
        sa.Column("cancelled_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("cancelled_by", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("cancel_reason", sa.String(500), nullable=True),
        *AUDIT(),
        sa.CheckConstraint("method IN ('digital', 'paper')", name="ck_partner_contracts_method"),
        sa.CheckConstraint(
            "status IN ('sent', 'changes_requested', 'partner_signed', 'signed', 'cancelled')",
            name="ck_partner_contracts_status",
        ),
        sa.CheckConstraint(
            "method = 'digital' OR (status = 'signed' AND document_url IS NOT NULL)", name="ck_partner_contracts_paper"
        ),
        sa.CheckConstraint(
            "method = 'paper' OR (terms IS NOT NULL AND terms_hash IS NOT NULL)",
            name="ck_partner_contracts_digital_terms",
        ),
        sa.CheckConstraint(
            "(status = 'signed') = (agreement_id IS NOT NULL)", name="ck_partner_contracts_signed_agreement"
        ),
        sa.CheckConstraint(
            "method = 'paper' OR status NOT IN ('partner_signed', 'signed') OR partner_signed_at IS NOT NULL",
            name="ck_partner_contracts_partner_signed",
        ),
        sa.CheckConstraint(
            "method = 'paper' OR status <> 'signed' OR agency_signed_at IS NOT NULL",
            name="ck_partner_contracts_agency_signed",
        ),
        # Same agency, same partner: a contract can't point at another agency's partner or agreement.
        sa.ForeignKeyConstraint(
            ["partner_id", "tenant_id"], ["partners.id", "partners.tenant_id"],
            name="fk_partner_contracts_partner_same_agency",
        ),
        sa.ForeignKeyConstraint(
            ["agreement_id", "partner_id", "tenant_id"],
            ["partner_agreements.id", "partner_agreements.partner_id", "partner_agreements.tenant_id"],
            name="fk_partner_contracts_agreement_same_partner",
        ),
    )
    op.create_index("ix_partner_contracts_partner", "partner_contracts", ["tenant_id", "partner_id", "created_at"])
    op.create_index(
        "uq_partner_contracts_one_open", "partner_contracts", ["partner_id"], unique=True,
        postgresql_where=sa.text("status IN ('sent', 'changes_requested', 'partner_signed')"),
    )
    _rls(
        "partner_contracts",
        read=f"{PRIVILEGED} OR {AGENCY_CONTEXT} OR {OWNING_PARTNER}",
        write=f"{PRIVILEGED} OR {AGENCY_USER} OR {OWNING_PARTNER}",
    )

    # A partner may only sign their own sent contract, or ask for changes to it.
    op.execute(
        """
        CREATE FUNCTION partner_contracts_partner_guard() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF app_current_partner_id() IS NOT NULL AND NOT (
                (OLD.status = 'sent' AND NEW.status = 'partner_signed'
                 AND NEW.partner_signed_at IS NOT NULL AND NEW.partner_signer_name IS NOT NULL
                 AND NEW.partner_signature_url IS NOT NULL
                 AND (to_jsonb(NEW) - ARRAY['status', 'partner_signed_at', 'partner_signer_name',
                                            'partner_signature_url', 'partner_sign_ip', 'updated_at'])
                     IS NOT DISTINCT FROM
                     (to_jsonb(OLD) - ARRAY['status', 'partner_signed_at', 'partner_signer_name',
                                            'partner_signature_url', 'partner_sign_ip', 'updated_at']))
                OR
                (OLD.status = 'sent' AND NEW.status = 'changes_requested' AND NEW.partner_note IS NOT NULL
                 AND (to_jsonb(NEW) - ARRAY['status', 'partner_note', 'changes_requested_at', 'updated_at'])
                     IS NOT DISTINCT FROM
                     (to_jsonb(OLD) - ARRAY['status', 'partner_note', 'changes_requested_at', 'updated_at']))
            ) THEN
                RAISE EXCEPTION 'A partner may only sign their own contract or ask for changes to it'
                    USING ERRCODE = '42501';
            END IF;
            RETURN NEW;
        END $$;
        """
    )
    op.execute(
        "CREATE TRIGGER partner_contracts_partner_guard BEFORE UPDATE ON partner_contracts "
        "FOR EACH ROW EXECUTE FUNCTION partner_contracts_partner_guard()"
    )

    # For everyone: what the partner signed can't change; signed or cancelled contracts are final.
    op.execute(
        """
        CREATE FUNCTION partner_contracts_freeze() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF OLD.status IN ('signed', 'cancelled') THEN
                IF (to_jsonb(NEW) - 'updated_at') IS DISTINCT FROM (to_jsonb(OLD) - 'updated_at') THEN
                    RAISE EXCEPTION 'A signed or cancelled contract can''t be changed' USING ERRCODE = '42501';
                END IF;
            ELSIF OLD.status = 'partner_signed' THEN
                IF NEW.status NOT IN ('partner_signed', 'signed', 'cancelled')
                   OR (to_jsonb(NEW) - ARRAY['status', 'agency_signed_at', 'agency_signed_by', 'agency_signer_name',
                                             'agency_signature_url', 'agreement_id', 'cancelled_at', 'cancelled_by',
                                             'cancel_reason', 'updated_at'])
                      IS DISTINCT FROM
                      (to_jsonb(OLD) - ARRAY['status', 'agency_signed_at', 'agency_signed_by', 'agency_signer_name',
                                             'agency_signature_url', 'agreement_id', 'cancelled_at', 'cancelled_by',
                                             'cancel_reason', 'updated_at'])
                THEN
                    RAISE EXCEPTION 'The partner has signed this contract; its wording can''t change'
                        USING ERRCODE = '42501';
                END IF;
            END IF;
            RETURN NEW;
        END $$;
        """
    )
    op.execute(
        "CREATE TRIGGER partner_contracts_freeze BEFORE UPDATE ON partner_contracts "
        "FOR EACH ROW EXECUTE FUNCTION partner_contracts_freeze()"
    )

    # Signed copies already attached to agreements become signed paper contracts.
    op.execute(
        """
        DO $$
        BEGIN
            PERFORM set_config('app.is_system', 'true', true);
            INSERT INTO partner_contracts
                (tenant_id, partner_id, method, status, starts_on, document_url, agreement_id, created_by, created_at)
            SELECT a.tenant_id, a.partner_id, 'paper', 'signed', a.starts_on, a.document_url, a.id, a.created_by,
                   COALESCE(a.updated_at, now())
            FROM partner_agreements a
            WHERE a.document_url IS NOT NULL;
            PERFORM set_config('app.is_system', 'false', true);
        END $$;
        """
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS partner_contracts")
    op.execute("DROP FUNCTION IF EXISTS partner_contracts_partner_guard()")
    op.execute("DROP FUNCTION IF EXISTS partner_contracts_freeze()")
    op.execute("DROP TABLE IF EXISTS partner_contract_clauses")
