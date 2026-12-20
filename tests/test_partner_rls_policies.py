"""Static guarantees about partner RLS. No database needed.

These pin the policy definitions so a future edit cannot quietly let partners
write money rows, let tenant-only sessions (client portal, public links) write
partner data, or let a partner session reach core agency tables.
"""
import importlib.util
from pathlib import Path

import pytest

VERSIONS = Path(__file__).resolve().parents[1] / "alembic" / "versions"


def _load(revision: str):
    path = next(VERSIONS.glob(f"{revision}_*.py"))
    spec = importlib.util.spec_from_file_location(f"migration_{revision}", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


M = _load("ebe415d05890")
PARTNER_CLAUSES = (M.SELF_PARTNER, M.OWNING_PARTNER, M.PARTNER_VEHICLE)
NOT_PARTNER = "(app_current_partner_id() IS NOT NULL AND"


def test_partner_clauses_use_partner_identity_and_partner_tenant_only():
    for clause in PARTNER_CLAUSES:
        assert "app_current_partner_id() IS NOT NULL" in clause
        assert "tenant_id = app_current_partner_tenant_id()" in clause
        # Never the staff identity: partner sessions don't set these.
        assert "app_current_user_id()" not in clause
        assert "app_current_tenant_id()" not in clause


def test_agency_writes_require_a_logged_in_agency_user_in_the_same_tenant():
    assert "app_current_user_id() IS NOT NULL" in M.AGENCY_USER
    assert "tenant_id = app_current_tenant_id()" in M.AGENCY_USER


def test_every_partner_table_has_all_four_policies():
    assert set(M.POLICIES) == {
        "partners",
        "partner_refresh_tokens",
        "partner_notifications",
        "partner_trips",
        "partner_ledger_entries",
    }
    for table, rules in M.POLICIES.items():
        assert set(rules) == {"read", "insert", "update", "delete"}, table


@pytest.mark.parametrize("table", ["partner_trips", "partner_ledger_entries"])
def test_partners_read_their_trips_and_money_but_never_write_them(table):
    rules = M.POLICIES[table]
    assert M.OWNING_PARTNER in rules["read"]
    for command in ("insert", "update", "delete"):
        assert NOT_PARTNER not in rules[command], (table, command)


def test_money_is_append_only():
    rules = M.POLICIES["partner_ledger_entries"]
    assert rules["update"] == M.PRIVILEGED
    assert rules["delete"] == M.PRIVILEGED


def test_partners_cannot_create_accounts_or_notifications():
    for table in ("partners", "partner_notifications"):
        assert NOT_PARTNER not in M.POLICIES[table]["insert"]


def test_only_the_system_or_super_admin_can_delete_accounts_and_tokens():
    for table in ("partners", "partner_refresh_tokens", "partner_notifications"):
        assert M.POLICIES[table]["delete"] == M.PRIVILEGED


def test_core_grants_are_limited_to_own_cars_and_own_agency():
    grants = {(table, command) for _, table, command, *_ in M.CORE_GRANTS}
    assert grants == {
        ("vehicles", "SELECT"),
        ("vehicles", "INSERT"),
        ("vehicles", "UPDATE"),
        ("tenants", "SELECT"),
        ("tenant_profiles", "SELECT"),
    }
    for _, _, command, using, check in M.CORE_GRANTS:
        for clause in (using, check):
            if clause:
                assert "app_current_partner_id() IS NOT NULL" in clause
                assert "app_current_partner_tenant_id()" in clause


def test_partners_get_no_grant_on_bookings_clients_or_money():
    tables = {table for _, table, *_ in M.CORE_GRANTS}
    for forbidden in ("bookings", "clients", "invoices", "payments", "drivers", "users"):
        assert forbidden not in tables
