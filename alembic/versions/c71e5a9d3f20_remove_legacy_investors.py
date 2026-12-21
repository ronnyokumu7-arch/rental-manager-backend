"""Remove the legacy investor feature (replaced by partners).

Drops the three investor tables, their enum types, the investor-only columns
on vehicles, bookings and users, and the app_is_investor() security function.

Safety:
- Refuses to run (and changes nothing) if any investor data still exists.
  The counts run as the system for that check only, because row-level
  security would otherwise hide every row and the check would pass blindly.
  The test investor data was wiped on 2026-12-20, so every check should pass.
- Every core-table security rule has a "NOT app_is_investor()" check. With the
  investor role gone that check is always true, so removing it changes nothing
  for staff, partners, clients or the system. The rewrite is verified in the
  same transaction, and app_is_investor() is dropped WITHOUT cascade, so the
  migration fails if any rule still depends on it.
- Irreversible: restore from the pre-deploy backup to go back.

Revision ID: c71e5a9d3f20
Revises: 8e4b2d6f1a37
"""
from alembic import op

revision = "c71e5a9d3f20"
down_revision = "8e4b2d6f1a37"
branch_labels = None
depends_on = None


GUARD = """
DO $$
DECLARE
    leftovers text := '';
    n bigint;
BEGIN
    -- Count as the system: under row-level security an anonymous session sees no rows.
    PERFORM set_config('app.is_system', 'true', true);
    SELECT count(*) INTO n FROM investor_contracts;
    IF n > 0 THEN leftovers := leftovers || format(' investor_contracts=%s', n); END IF;
    SELECT count(*) INTO n FROM investor_leases;
    IF n > 0 THEN leftovers := leftovers || format(' investor_leases=%s', n); END IF;
    SELECT count(*) INTO n FROM investor_ledger_entries;
    IF n > 0 THEN leftovers := leftovers || format(' investor_ledger_entries=%s', n); END IF;
    SELECT count(*) INTO n FROM users WHERE role::text = 'investor';
    IF n > 0 THEN leftovers := leftovers || format(' investor_users=%s', n); END IF;
    SELECT count(*) INTO n FROM users
        WHERE mpesa_phone IS NOT NULL OR bank_name IS NOT NULL
           OR bank_account_number IS NOT NULL OR bank_account_name IS NOT NULL;
    IF n > 0 THEN leftovers := leftovers || format(' users_with_payout_details=%s', n); END IF;
    SELECT count(*) INTO n FROM vehicles
        WHERE owner_id IS NOT NULL OR investor_lease_rate IS NOT NULL
           OR expected_lease_rate IS NOT NULL OR lease_rate_locked;
    IF n > 0 THEN leftovers := leftovers || format(' investor_vehicles=%s', n); END IF;
    SELECT count(*) INTO n FROM bookings
        WHERE investor_lease_rate IS NOT NULL OR investor_lease_rate_type IS NOT NULL;
    IF n > 0 THEN leftovers := leftovers || format(' investor_bookings=%s', n); END IF;

    IF leftovers <> '' THEN
        RAISE EXCEPTION 'Investor data still exists, nothing was changed:%', leftovers;
    END IF;
    PERFORM set_config('app.is_system', 'false', true);
END $$;
"""

REWRITE_POLICIES = """
DO $$
DECLARE
    r record;
    q text;
    c text;
    stmt text;
BEGIN
    FOR r IN
        SELECT schemaname, tablename, policyname, qual, with_check
        FROM pg_policies
        WHERE qual LIKE '%app_is_investor%' OR with_check LIKE '%app_is_investor%'
    LOOP
        q := r.qual;
        c := r.with_check;
        -- Investor-only branches (always false once the role is gone).
        q := replace(q, ' OR (app_is_investor() AND (tenant_id = app_current_tenant_id()) AND (owner_id = app_current_user_id()))', '');
        c := replace(c, ' OR (app_is_investor() AND (tenant_id = app_current_tenant_id()) AND (owner_id = app_current_user_id()))', '');
        q := replace(q, ' OR (app_is_investor() AND (id = app_current_user_id()) AND (tenant_id = app_current_tenant_id()))', '');
        c := replace(c, ' OR (app_is_investor() AND (id = app_current_user_id()) AND (tenant_id = app_current_tenant_id()))', '');
        -- "Not an investor" checks (always true once the role is gone).
        q := replace(q, '(NOT app_is_investor()) AND ', '');
        c := replace(c, '(NOT app_is_investor()) AND ', '');

        IF coalesce(q, '') LIKE '%app_is_investor%' OR coalesce(c, '') LIKE '%app_is_investor%' THEN
            RAISE EXCEPTION 'Unexpected investor rule shape on %.%: % / %', r.tablename, r.policyname, q, c;
        END IF;

        stmt := format('ALTER POLICY %I ON %I.%I', r.policyname, r.schemaname, r.tablename);
        IF q IS NOT NULL THEN stmt := stmt || ' USING (' || q || ')'; END IF;
        IF c IS NOT NULL THEN stmt := stmt || ' WITH CHECK (' || c || ')'; END IF;
        EXECUTE stmt;
    END LOOP;

    IF EXISTS (
        SELECT 1 FROM pg_policies
        WHERE qual LIKE '%app_is_investor%' OR with_check LIKE '%app_is_investor%'
           OR qual LIKE '%owner_id = app_current_user_id%' OR with_check LIKE '%owner_id = app_current_user_id%'
    ) THEN
        RAISE EXCEPTION 'Investor rules remain after the rewrite';
    END IF;
END $$;
"""


def upgrade() -> None:
    op.execute(GUARD)

    # Investor-only read rules on the agency tables.
    op.execute("DROP POLICY IF EXISTS investor_read_associated_tenant ON tenants")
    op.execute("DROP POLICY IF EXISTS investor_read_own_agency_profile ON tenant_profiles")

    # Investor tables (the ledger references contracts, so it goes first).
    op.execute("DROP TABLE investor_ledger_entries")
    op.execute("DROP TABLE investor_contracts")
    op.execute("DROP TABLE investor_leases")
    for enum_type in ("investorledgerstatus", "investorledgertype", "investorcontractstatus", "leasestatus", "leasetype"):
        op.execute(f"DROP TYPE IF EXISTS {enum_type}")

    op.execute(REWRITE_POLICIES)
    # No CASCADE: fails if anything still uses it.
    op.execute("DROP FUNCTION app_is_investor()")

    op.execute("DROP INDEX IF EXISTS ix_vehicles_owner_id")
    for column in ("owner_id", "investor_lease_rate", "expected_lease_rate", "lease_rate_type", "lease_rate_locked"):
        op.drop_column("vehicles", column)
    for column in ("investor_lease_rate", "investor_lease_rate_type"):
        op.drop_column("bookings", column)
    for column in ("mpesa_phone", "bank_name", "bank_account_number", "bank_account_name"):
        op.drop_column("users", column)
    # The 'investor' label stays in the userrole enum type: removing an enum
    # label means rebuilding the type, which is not worth the risk. No row uses it.


def downgrade() -> None:
    raise NotImplementedError("Removing investors is irreversible. Restore from the pre-deploy backup.")
