"""Signed contracts keep the master terms and additional notes they were signed with.

The agency's master terms and additional notes (tenant_profiles.contract_terms /
contract_footer) used to be read live, so editing them changed how older signed
contracts printed. From now on signing saves them in the contract's clause record
(signed_clauses["notes"], app.services.contract_clauses).

This saves today's wording on every signed contract and kept version that has a
clause record: exactly what they print today, so nothing they show changes, and
later edits no longer reach them. Downgrade takes the saved notes off again.

Revision ID: e1a3c5e7f9b2
Revises: d7f9b1c3e5a6
Create Date: 2026-12-30
"""
from alembic import op

revision = "e1a3c5e7f9b2"
down_revision = "d7f9b1c3e5a6"
branch_labels = None
depends_on = None

NOTES = """jsonb_build_object(
    'terms', (SELECT NULLIF(p.contract_terms, '') FROM tenant_profiles p WHERE p.tenant_id = {t}.tenant_id),
    'footer', (SELECT NULLIF(p.contract_footer, '') FROM tenant_profiles p WHERE p.tenant_id = {t}.tenant_id)
)"""

HAS_RECORD = "signed_clauses IS NOT NULL AND json_typeof(signed_clauses) = 'object' AND signed_clauses->'notes' IS NULL"


def upgrade() -> None:
    op.execute("SELECT set_config('app.is_system', 'true', true)")
    op.execute(
        f"""UPDATE contracts SET signed_clauses =
              (signed_clauses::jsonb || jsonb_build_object('notes', {NOTES.format(t='contracts')}))::json
            WHERE {HAS_RECORD} AND (signed_by_client IS TRUE OR status = 'signed')"""
    )
    op.execute(
        f"""UPDATE contract_versions SET signed_clauses =
              (signed_clauses::jsonb || jsonb_build_object('notes', {NOTES.format(t='contract_versions')}))::json
            WHERE {HAS_RECORD}"""
    )


def downgrade() -> None:
    op.execute("SELECT set_config('app.is_system', 'true', true)")
    for table in ("contracts", "contract_versions"):
        op.execute(
            f"""UPDATE {table} SET signed_clauses = (signed_clauses::jsonb - 'notes')::json
                WHERE signed_clauses IS NOT NULL AND json_typeof(signed_clauses) = 'object'
                  AND signed_clauses->'notes' IS NOT NULL"""
        )
