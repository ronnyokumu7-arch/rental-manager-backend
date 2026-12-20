-- Behavioural RLS tests for the partners foundation migration.
-- Run as the NON-superuser table owner (FORCE RLS applies, like production).
-- Every check raises an exception on failure; the run stops at the first one.
--
-- NEVER run this against production: it inserts and deletes seed rows
-- (ids 901-992). Use a throwaway database at the latest migration, e.g.:
--   1. pg_dump "$PROD_DB_URL" --schema-only --no-owner --no-privileges -f prod_schema.sql
--   2. load it into a scratch database owned by a NON-superuser role
--   3. alembic stamp <production revision> && alembic upgrade head
--   4. psql -U <that role> -d <scratch db> -f tests/sql/rls_partner_tests.sql
-- The last line printed must be: ALL PARTNER RLS TESTS PASSED
\set ON_ERROR_STOP on
\set QUIET on
SET client_min_messages = notice;

-- ── Helpers (dropped at the end) ────────────────────────────────────────────
CREATE OR REPLACE FUNCTION pg_temp.expect_count(label text, sql text, expected int) RETURNS void
LANGUAGE plpgsql AS $$
DECLARE n int;
BEGIN
    EXECUTE 'SELECT count(*) FROM (' || sql || ') q' INTO n;
    IF n <> expected THEN
        RAISE EXCEPTION 'FAIL %: expected % rows, got %', label, expected, n;
    END IF;
    RAISE NOTICE 'PASS %', label;
END $$;

CREATE OR REPLACE FUNCTION pg_temp.expect_denied(label text, sql text) RETURNS void
LANGUAGE plpgsql AS $$
BEGIN
    BEGIN
        EXECUTE sql;
    EXCEPTION WHEN insufficient_privilege THEN
        RAISE NOTICE 'PASS % (denied)', label;
        RETURN;
    END;
    RAISE EXCEPTION 'FAIL %: statement was allowed', label;
END $$;

CREATE OR REPLACE FUNCTION pg_temp.expect_rows_changed(label text, sql text, expected int) RETURNS void
LANGUAGE plpgsql AS $$
DECLARE n int;
BEGIN
    EXECUTE sql;
    GET DIAGNOSTICS n = ROW_COUNT;
    IF n <> expected THEN
        RAISE EXCEPTION 'FAIL %: expected % rows changed, got %', label, expected, n;
    END IF;
    RAISE NOTICE 'PASS % (% rows changed)', label, n;
END $$;

CREATE OR REPLACE FUNCTION pg_temp.expect_error(label text, sql text, code text) RETURNS void
LANGUAGE plpgsql AS $$
BEGIN
    BEGIN
        EXECUTE sql;
    EXCEPTION WHEN OTHERS THEN
        IF SQLSTATE = code THEN
            RAISE NOTICE 'PASS % (rejected: %)', label, SQLERRM;
            RETURN;
        END IF;
        RAISE EXCEPTION 'FAIL %: expected SQLSTATE %, got % (%)', label, code, SQLSTATE, SQLERRM;
    END;
    RAISE EXCEPTION 'FAIL %: statement succeeded', label;
END $$;

CREATE OR REPLACE FUNCTION pg_temp.as_session(
    user_id text, tenant_id text, partner_id text, partner_tenant_id text, is_system text
) RETURNS void LANGUAGE sql AS $$
    SELECT set_config('app.user_id', user_id, true),
           set_config('app.tenant_id', tenant_id, true),
           set_config('app.partner_id', partner_id, true),
           set_config('app.partner_tenant_id', partner_tenant_id, true),
           set_config('app.is_system', is_system, true),
           set_config('app.is_super_admin', 'false', true),
           set_config('app.is_investor', 'false', true),
           set_config('app.public_token', '', true),
           set_config('app.public_token_hash', '', true),
           set_config('app.public_user_id', '', true),
           set_config('app.public_email', '', true);
$$;

-- ── Seed as the system ──────────────────────────────────────────────────────
BEGIN;
SELECT pg_temp.as_session('', '', '', '', 'true');
INSERT INTO tenants (id, name, email) VALUES (901, 'Agency A', 'a@test.invalid'), (902, 'Agency B', 'b@test.invalid');
INSERT INTO users (id, tenant_id, full_name, email) VALUES (911, 901, 'Staff A', 'staff-a@test.invalid');
INSERT INTO clients (id, tenant_id, full_name, phone) VALUES (921, 901, 'Client A', '+254700000001'), (922, 902, 'Client B', '+254700000002');
INSERT INTO partners (id, tenant_id, full_name, email) VALUES (931, 901, 'Partner A', 'pa@test.invalid'), (932, 902, 'Partner B', 'pb@test.invalid');
INSERT INTO vehicles (id, tenant_id, make, model, year, plate_number, partner_id) VALUES
    (941, 901, 'Toyota', 'Prado', 2022, 'TEST 941A', 931),
    (942, 901, 'Toyota', 'Axio', 2020, 'TEST 942A', NULL),
    (943, 902, 'Mazda', 'CX-5', 2021, 'TEST 943B', 932);
INSERT INTO bookings (id, booking_number, tenant_id, client_id, vehicle_id, start_date, end_date, total_amount, currency_code, status, is_archived) VALUES
    (951, 'T-951', 901, 921, 941, now(), now() + interval '3 days', 15000, 'KES', 'active', false),
    (952, 'T-952', 901, 921, 942, now(), now() + interval '3 days', 9000, 'KES', 'active', false),
    (953, 'T-953', 902, 922, 943, now(), now() + interval '3 days', 12000, 'KES', 'active', false);
INSERT INTO partner_trips (id, tenant_id, partner_id, vehicle_id, booking_id, started_at, rate, rate_type) VALUES
    (961, 901, 931, 941, 951, now() - interval '30 hours', 3000, 'daily'),
    (963, 902, 932, 943, 953, now() - interval '5 hours', 2500, 'daily');
INSERT INTO partner_ledger_entries (id, tenant_id, partner_id, vehicle_id, trip_id, entry_type, amount, day_index, period_date, description) VALUES
    (971, 901, 931, 941, 961, 'earning', 3000, 1, current_date, 'day 1'),
    (972, 902, 932, 943, 963, 'earning', 2500, 1, current_date, 'day 1');
INSERT INTO partner_agreements (id, tenant_id, partner_id, starts_on) VALUES
    (981, 901, 931, current_date - 30),
    (982, 902, 932, current_date - 10);
INSERT INTO partner_vehicle_assignments (id, tenant_id, partner_id, vehicle_id, agreement_id, daily_rate) VALUES
    (991, 901, 931, 941, 981, 3000),
    (992, 902, 932, 943, 982, 2500);
COMMIT;

-- ── Partner A session (partner 931 @ agency 901) ────────────────────────────
\echo '--- Partner A session'
BEGIN;
SELECT pg_temp.as_session('', '', '931', '901', 'false');
SELECT pg_temp.expect_count('partner sees no bookings', 'SELECT 1 FROM bookings', 0);
SELECT pg_temp.expect_count('partner sees no clients', 'SELECT 1 FROM clients', 0);
SELECT pg_temp.expect_count('partner sees no staff users', 'SELECT 1 FROM users', 0);
SELECT pg_temp.expect_count('partner sees only own car', 'SELECT 1 FROM vehicles WHERE id = 941', 1);
SELECT pg_temp.expect_count('partner sees no other cars', 'SELECT 1 FROM vehicles WHERE id <> 941', 0);
SELECT pg_temp.expect_count('partner sees own trip only', 'SELECT 1 FROM partner_trips', 1);
SELECT pg_temp.expect_count('partner sees own ledger only', 'SELECT 1 FROM partner_ledger_entries WHERE id = 971', 1);
SELECT pg_temp.expect_count('partner sees no other ledger', 'SELECT 1 FROM partner_ledger_entries WHERE id <> 971', 0);
SELECT pg_temp.expect_count('partner sees only themself', 'SELECT 1 FROM partners', 1);
SELECT pg_temp.expect_count('partner sees own agency only', 'SELECT 1 FROM tenants', 1);
SELECT pg_temp.expect_denied('partner cannot write money',
    $$INSERT INTO partner_ledger_entries (tenant_id, partner_id, entry_type, amount, description)
      VALUES (901, 931, 'payout', 100000, 'self-payout')$$);
SELECT pg_temp.expect_rows_changed('partner cannot edit money',
    'UPDATE partner_ledger_entries SET amount = 999999 WHERE id = 971', 0);
SELECT pg_temp.expect_rows_changed('partner cannot delete money',
    'DELETE FROM partner_ledger_entries WHERE id = 971', 0);
SELECT pg_temp.expect_denied('partner cannot create trips',
    $$INSERT INTO partner_trips (tenant_id, partner_id, vehicle_id, started_at) VALUES (901, 931, 941, now())$$);
SELECT pg_temp.expect_rows_changed('partner cannot edit trips',
    'UPDATE partner_trips SET started_at = started_at - interval ''10 days''', 0);
SELECT pg_temp.expect_denied('partner cannot hand own car to another partner',
    'UPDATE vehicles SET partner_id = 932 WHERE id = 941');
SELECT pg_temp.expect_denied('partner cannot move own car to another agency',
    'UPDATE vehicles SET tenant_id = 902 WHERE id = 941');
SELECT pg_temp.expect_rows_changed('partner cannot edit agency cars',
    'UPDATE vehicles SET make = ''X'' WHERE id = 942', 0);
SELECT pg_temp.expect_denied('partner cannot add a car to another agency',
    $$INSERT INTO vehicles (tenant_id, make, model, year, plate_number, partner_id) VALUES (902, 'A', 'B', 2020, 'TEST X1', 931)$$);
SELECT pg_temp.expect_rows_changed('partner can list a car in own agency',
    $$INSERT INTO vehicles (tenant_id, make, model, year, plate_number, partner_id) VALUES (901, 'Honda', 'Fit', 2019, 'TEST P1', 931)$$, 1);
SELECT pg_temp.expect_denied('partner cannot create notifications',
    $$INSERT INTO partner_notifications (tenant_id, partner_id, type, title, message) VALUES (901, 931, 'x', 'x', 'x')$$);
SELECT pg_temp.expect_denied('partner cannot create partner accounts',
    $$INSERT INTO partners (tenant_id, full_name, email) VALUES (901, 'Fake', 'fake@test.invalid')$$);
SELECT pg_temp.expect_count('partner sees own agreement only', 'SELECT 1 FROM partner_agreements', 1);
SELECT pg_temp.expect_count('partner sees own car assignment only', 'SELECT 1 FROM partner_vehicle_assignments', 1);
SELECT pg_temp.expect_denied('partner cannot create an agreement',
    $$INSERT INTO partner_agreements (tenant_id, partner_id, starts_on) VALUES (901, 931, current_date)$$);
SELECT pg_temp.expect_rows_changed('partner cannot change own agreement',
    'UPDATE partner_agreements SET payout_day = 1', 0);
SELECT pg_temp.expect_denied('partner cannot assign cars to themself',
    $$INSERT INTO partner_vehicle_assignments (tenant_id, partner_id, vehicle_id, agreement_id, daily_rate)
      VALUES (901, 931, 942, 981, 9999)$$);
SELECT pg_temp.expect_rows_changed('partner cannot raise own rate',
    'UPDATE partner_vehicle_assignments SET daily_rate = 99999', 0);
ROLLBACK;

-- ── Spoofed partner session: right partner id, wrong agency ────────────────
\echo '--- Spoofed partner session'
BEGIN;
SELECT pg_temp.as_session('', '', '931', '902', 'false');
SELECT pg_temp.expect_count('wrong-agency partner sees no ledger', 'SELECT 1 FROM partner_ledger_entries', 0);
SELECT pg_temp.expect_count('wrong-agency partner sees no cars', 'SELECT 1 FROM vehicles', 0);
SELECT pg_temp.expect_count('wrong-agency partner sees no account', 'SELECT 1 FROM partners', 0);
SELECT pg_temp.expect_count('wrong-agency partner sees no agreements', 'SELECT 1 FROM partner_agreements', 0);
SELECT pg_temp.expect_count('wrong-agency partner sees no assignments', 'SELECT 1 FROM partner_vehicle_assignments', 0);
ROLLBACK;

-- ── Partner B session (partner 932 @ agency 902) ────────────────────────────
\echo '--- Partner B session'
BEGIN;
SELECT pg_temp.as_session('', '', '932', '902', 'false');
SELECT pg_temp.expect_count('partner B sees only own ledger', 'SELECT 1 FROM partner_ledger_entries WHERE id = 972', 1);
SELECT pg_temp.expect_count('partner B never sees partner A money', 'SELECT 1 FROM partner_ledger_entries WHERE id = 971', 0);
ROLLBACK;

-- ── Client-portal / public-link session (tenant id only) ────────────────────
\echo '--- Tenant-only session (client portal, public links)'
BEGIN;
SELECT pg_temp.as_session('', '901', '', '', 'false');
SELECT pg_temp.expect_count('tenant-only session sees no partner trips', 'SELECT 1 FROM partner_trips', 0);
SELECT pg_temp.expect_count('tenant-only session sees no partner money', 'SELECT 1 FROM partner_ledger_entries', 0);
SELECT pg_temp.expect_count('tenant-only session sees no partners', 'SELECT 1 FROM partners', 0);
SELECT pg_temp.expect_count('tenant-only session sees no agreements', 'SELECT 1 FROM partner_agreements', 0);
SELECT pg_temp.expect_count('tenant-only session sees no partner rates', 'SELECT 1 FROM partner_vehicle_assignments', 0);
SELECT pg_temp.expect_denied('tenant-only session cannot create trips',
    $$INSERT INTO partner_trips (tenant_id, partner_id, vehicle_id, booking_id, started_at) VALUES (901, 931, 942, 952, now())$$);
ROLLBACK;

-- ── Agency user session (staff 911 @ agency 901) ────────────────────────────
\echo '--- Agency user session'
BEGIN;
SELECT pg_temp.as_session('911', '901', '', '', 'false');
SELECT pg_temp.expect_count('agency sees own partner trips', 'SELECT 1 FROM partner_trips', 1);
SELECT pg_temp.expect_count('agency sees only own agency money', 'SELECT 1 FROM partner_ledger_entries', 1);
SELECT pg_temp.expect_count('agency sees only own partners', 'SELECT 1 FROM partners', 1);
SELECT pg_temp.expect_rows_changed('agency can create a trip',
    $$INSERT INTO partner_trips (tenant_id, partner_id, vehicle_id, booking_id, started_at) VALUES (901, 931, 942, 952, now())$$, 1);
SELECT pg_temp.expect_denied('agency cannot create a trip in another agency',
    $$INSERT INTO partner_trips (tenant_id, partner_id, vehicle_id, started_at) VALUES (902, 932, 943, now())$$);
SELECT pg_temp.expect_rows_changed('agency can record a payout',
    $$INSERT INTO partner_ledger_entries (tenant_id, partner_id, entry_type, amount, period_date, payout_method, payout_reference, description)
      VALUES (901, 931, 'payout', 3000, current_date - 30, 'mpesa', 'QX12AB', 'payout')$$, 1);
SELECT pg_temp.expect_rows_changed('agency cannot edit money (append-only)',
    'UPDATE partner_ledger_entries SET amount = 1 WHERE id = 971', 0);
SELECT pg_temp.expect_rows_changed('agency cannot delete money',
    'DELETE FROM partner_ledger_entries WHERE id = 971', 0);
SELECT pg_temp.expect_rows_changed('agency cannot delete partner accounts',
    'DELETE FROM partners WHERE id = 931', 0);
SELECT pg_temp.expect_count('agency sees only own agreements', 'SELECT 1 FROM partner_agreements', 1);
SELECT pg_temp.expect_count('agency sees only own assignments', 'SELECT 1 FROM partner_vehicle_assignments', 1);
SELECT pg_temp.expect_rows_changed('agency can assign another car',
    $$INSERT INTO partner_vehicle_assignments (tenant_id, partner_id, vehicle_id, agreement_id, daily_rate)
      VALUES (901, 931, 942, 981, 2000)$$, 1);
SELECT pg_temp.expect_rows_changed('agency can close an assignment',
    'UPDATE partner_vehicle_assignments SET unassigned_at = now() WHERE id = 991', 1);
SELECT pg_temp.expect_rows_changed('agency cannot touch another agency assignment',
    'UPDATE partner_vehicle_assignments SET daily_rate = 1 WHERE id = 992', 0);
SELECT pg_temp.expect_denied('agency cannot create an agreement in another agency',
    $$INSERT INTO partner_agreements (tenant_id, partner_id, starts_on) VALUES (902, 932, current_date)$$);
SELECT pg_temp.expect_rows_changed('agency cannot delete agreements',
    'DELETE FROM partner_agreements WHERE id = 981', 0);
SELECT pg_temp.expect_rows_changed('agency cannot delete assignment history',
    'DELETE FROM partner_vehicle_assignments WHERE id = 991', 0);
ROLLBACK;

-- ── Cross-agency links (own tenant_id passes RLS; the keys must refuse) ────
\echo '--- Cross-agency guards'
BEGIN;
SELECT pg_temp.as_session('911', '901', '', '', 'false');
SELECT pg_temp.expect_error('agency A cannot sign agency B partner',
    $$INSERT INTO partner_agreements (tenant_id, partner_id, status, starts_on, ended_on)
      VALUES (901, 932, 'ended', current_date - 5, current_date)$$, '23503');
SELECT pg_temp.expect_error('agency A cannot assign agency B car',
    $$INSERT INTO partner_vehicle_assignments (tenant_id, partner_id, vehicle_id, agreement_id, daily_rate, unassigned_at)
      VALUES (901, 931, 943, 981, 1000, now())$$, '23503');
SELECT pg_temp.expect_error('assignment must use the partner''s own agreement',
    $$INSERT INTO partner_vehicle_assignments (tenant_id, partner_id, vehicle_id, agreement_id, daily_rate)
      VALUES (901, 931, 942, 982, 1000)$$, '23503');
SELECT pg_temp.expect_error('agency A cannot pay agency B partner',
    $$INSERT INTO partner_ledger_entries (tenant_id, partner_id, entry_type, amount, period_date, description)
      VALUES (901, 932, 'payout', 100, current_date, 'x')$$, '23503');
SELECT pg_temp.expect_error('agency A cannot reverse agency B money',
    $$INSERT INTO partner_ledger_entries (tenant_id, partner_id, entry_type, amount, reverses_entry_id, description)
      VALUES (901, 931, 'earning', 2500, 972, 'x')$$, '23503');
SELECT pg_temp.expect_error('agency A cannot book earnings on agency B trip',
    $$INSERT INTO partner_ledger_entries (tenant_id, partner_id, trip_id, entry_type, amount, day_index, period_date, description)
      VALUES (901, 931, 963, 'earning', 2500, 2, current_date, 'x')$$, '23503');
SELECT pg_temp.expect_error('agency A cannot give a car to agency B partner',
    'UPDATE vehicles SET partner_id = 932 WHERE id = 942', '23503');
ROLLBACK;

-- ── Data rules enforced by the database (as system) ─────────────────────────
\echo '--- Database constraints'
BEGIN;
SELECT pg_temp.as_session('', '', '', '', 'true');
SELECT pg_temp.expect_error('only one running trip per car',
    $$INSERT INTO partner_trips (tenant_id, partner_id, vehicle_id, started_at) VALUES (901, 931, 941, now())$$, '23505');
SELECT pg_temp.expect_error('a trip day is recorded once',
    $$INSERT INTO partner_ledger_entries (tenant_id, partner_id, trip_id, entry_type, amount, day_index, period_date, description)
      VALUES (901, 931, 961, 'earning', 3000, 1, current_date, 'dup')$$, '23505');
SELECT pg_temp.expect_error('money amounts must be positive',
    $$INSERT INTO partner_ledger_entries (tenant_id, partner_id, entry_type, amount, description) VALUES (901, 931, 'payout', 0, 'x')$$, '23514');
SELECT pg_temp.expect_error('an earning needs its trip and day',
    $$INSERT INTO partner_ledger_entries (tenant_id, partner_id, entry_type, amount, description) VALUES (901, 931, 'earning', 10, 'x')$$, '23514');
SELECT pg_temp.expect_error('an active trip has no end',
    $$UPDATE partner_trips SET ended_at = now() WHERE id = 961$$, '23514');
SELECT pg_temp.expect_error('partner emails must be stored lowercase',
    $$INSERT INTO partners (tenant_id, full_name, email) VALUES (902, 'Upper', 'PA@TEST.INVALID')$$, '23514');
SELECT pg_temp.expect_error('partner emails are unique across all agencies',
    $$INSERT INTO partners (tenant_id, full_name, email) VALUES (902, 'Dup', 'pa@test.invalid')$$, '23505');
SELECT pg_temp.expect_error('a partner with money history cannot be deleted',
    'DELETE FROM partners WHERE id = 931', '23503');
SELECT pg_temp.expect_error('one active agreement per partner',
    $$INSERT INTO partner_agreements (tenant_id, partner_id, starts_on) VALUES (901, 931, current_date)$$, '23505');
SELECT pg_temp.expect_error('an ended agreement needs its end date',
    $$UPDATE partner_agreements SET status = 'ended' WHERE id = 981$$, '23514');
SELECT pg_temp.expect_error('an agreement cannot end before it starts',
    $$UPDATE partner_agreements SET status = 'ended', ended_on = starts_on - 1 WHERE id = 981$$, '23514');
SELECT pg_temp.expect_error('payday is a day of the month',
    'UPDATE partner_agreements SET payout_day = 32 WHERE id = 981', '23514');
SELECT pg_temp.expect_error('a car has one open assignment',
    $$INSERT INTO partner_vehicle_assignments (tenant_id, partner_id, vehicle_id, agreement_id, daily_rate)
      VALUES (901, 931, 941, 981, 3000)$$, '23505');
SELECT pg_temp.expect_error('partner daily rate must be positive',
    'UPDATE partner_vehicle_assignments SET daily_rate = 0 WHERE id = 991', '23514');
SELECT pg_temp.expect_error('payouts and deductions name their cycle',
    $$INSERT INTO partner_ledger_entries (tenant_id, partner_id, entry_type, amount, description) VALUES (901, 931, 'deduction', 10, 'x')$$, '23514');
SELECT pg_temp.expect_error('payout method is from the known list',
    $$INSERT INTO partner_ledger_entries (tenant_id, partner_id, entry_type, amount, period_date, payout_method, description)
      VALUES (901, 931, 'payout', 10, current_date, 'paypal', 'x')$$, '23514');
SELECT pg_temp.expect_error('payout details only on payouts',
    $$INSERT INTO partner_ledger_entries (tenant_id, partner_id, entry_type, amount, period_date, payout_method, description)
      VALUES (901, 931, 'deduction', 10, current_date, 'cash', 'x')$$, '23514');
SELECT pg_temp.expect_error('a reversal carries no trip day',
    $$INSERT INTO partner_ledger_entries (tenant_id, partner_id, trip_id, entry_type, amount, day_index, period_date, reverses_entry_id, description)
      VALUES (901, 931, 961, 'earning', 3000, 2, current_date, 971, 'x')$$, '23514');
SELECT pg_temp.expect_rows_changed('an earning can be reversed',
    $$INSERT INTO partner_ledger_entries (tenant_id, partner_id, entry_type, amount, reverses_entry_id, description)
      VALUES (901, 931, 'earning', 3000, 971, 'reversal')$$, 1);
SELECT pg_temp.expect_error('an entry is reversed only once',
    $$INSERT INTO partner_ledger_entries (tenant_id, partner_id, entry_type, amount, reverses_entry_id, description)
      VALUES (901, 931, 'earning', 3000, 971, 'again')$$, '23505');
ROLLBACK;

-- ── Clean up seed data ──────────────────────────────────────────────────────
BEGIN;
SELECT pg_temp.as_session('', '', '', '', 'true');
DELETE FROM partner_vehicle_assignments WHERE id IN (991, 992);
DELETE FROM partner_agreements WHERE id IN (981, 982);
DELETE FROM partner_ledger_entries WHERE id IN (971, 972);
DELETE FROM partner_trips WHERE id IN (961, 963);
DELETE FROM bookings WHERE id IN (951, 952, 953);
DELETE FROM vehicles WHERE id IN (941, 942, 943);
DELETE FROM partners WHERE id IN (931, 932);
DELETE FROM clients WHERE id IN (921, 922);
DELETE FROM users WHERE id = 911;
DELETE FROM tenants WHERE id IN (901, 902);
COMMIT;
\echo 'ALL PARTNER RLS TESTS PASSED'
