"""Vetting update policies: stop crashing when no agency is set.

The live database has two hand-made policies, vetting_update_clients and
vetting_update_drivers, that read the agency with
``current_setting('app.tenant_id', true)::integer``. The app sets that value to
'' when it works without an agency (system work such as the client email-code
sign-in), and casting '' to a number is an error, so those updates crash.

Same rule as before, using app_current_tenant_id(), which turns '' into NULL.
Only changes the policies when they exist (fresh databases don't have them).
No rows change.

Revision ID: a3c5e7f9b1d4
Revises: f2b4d6e8a0c1
"""
from alembic import op

revision = "a3c5e7f9b1d4"
down_revision = "f2b4d6e8a0c1"
branch_labels = None
depends_on = None

TABLES = {"vetting_update_clients": "clients", "vetting_update_drivers": "drivers"}
TOKEN = "((verification_token)::text = current_setting('app.public_token', true))"
SAFE = f"({TOKEN} OR (tenant_id = app_current_tenant_id()))"
OLD = f"({TOKEN} OR (tenant_id = (current_setting('app.tenant_id', true))::integer))"


def _alter(using: str) -> None:
    for policy, table in TABLES.items():
        op.execute(
            f"""
            DO $$
            BEGIN
                IF EXISTS (
                    SELECT 1 FROM pg_policies
                    WHERE schemaname = 'public' AND tablename = '{table}' AND policyname = '{policy}'
                ) THEN
                    EXECUTE $p$ALTER POLICY {policy} ON {table} USING {using}$p$;
                END IF;
            END
            $$;
            """
        )


def upgrade() -> None:
    _alter(SAFE)


def downgrade() -> None:
    _alter(OLD)
