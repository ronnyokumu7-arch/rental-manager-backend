# app/realtime/changes.py
"""Announce saved changes so open screens can refresh themselves.

Every ORM flush that adds, changes or deletes a row of a tracked table queues a
Postgres NOTIFY on CHANNEL inside the same transaction. Postgres delivers it
only if the transaction commits (a rollback drops it), so screens never hear
about a change that didn't happen.

A notice carries only the kind of row, its id and the ids needed to decide who
may hear about it (agency, client, partner, booking, user). It never carries
row data: screens re-read through the normal permission-checked endpoints.

Writes made with bulk UPDATE/DELETE statements or raw SQL are not announced;
screens also re-check on a slow timer, which covers them.
"""
from __future__ import annotations

import json
import logging
from typing import Any

from sqlalchemy import event, inspect, text
from sqlalchemy.orm import Session

logger = logging.getLogger(__name__)

CHANNEL = "rg_live"

# Postgres refuses NOTIFY payloads of 8000 bytes or more; stay well below.
_MAX_PAYLOAD = 7000
# A flush that touches more rows than this (a nightly job, an import) is
# announced per kind instead of per row.
_MAX_ROWS = 60

# table name → the kind screens refresh. Tables holding secrets or sign-in
# plumbing (tokens, login codes, devices) are left out. Notices never carry
# row data, so payment-channel tables are safe to announce.
TRACKED: dict[str, str] = {
    "bookings": "bookings",
    "airport_transfers": "bookings",
    "vehicles": "vehicles",
    "vehicle_photos": "vehicles",
    "clients": "clients",
    "client_invites": "client_invites",
    "drivers": "drivers",
    "invoices": "invoices",
    "payments": "payments",
    "refunds": "payments",
    "contract_versions": "contracts",
    "booking_charges": "bookings",
    "payment_verifications": "payments",
    "contracts": "contracts",
    "quotations": "quotations",
    "tasks": "tasks",
    "users": "users",
    "role_templates": "roles",
    "notifications": "notifications",
    "activity_logs": "activity",
    "document_registry": "documents",
    "tenants": "tenants",
    "tenant_profiles": "tenant",
    "tenant_policies": "tenant",
    # Payment channels show on invoices; the notice says only "agency details changed".
    "mpesa_configs": "tenant",
    "bank_account_configs": "tenant",
    "airtel_money_configs": "tenant",
    "paypal_configs": "tenant",
    "stripe_configs": "tenant",
    "subscriptions": "subscriptions",
    "commission_events": "commission",
    "commission_payments": "commission",
    "platform_settings": "platform",
    "partners": "partners",
    "partner_trips": "partner_trips",
    "partner_ledger_entries": "partner_ledger",
    "partner_agreements": "partner_agreements",
    "partner_vehicle_assignments": "partner_vehicles",
    "partner_time_off": "partner_time_off",
    "partner_car_submissions": "partner_car_offers",
    "partner_contracts": "partner_contracts",
    "partner_contract_changes": "partner_contracts",
    "partner_contract_versions": "partner_contracts",
    "partner_contract_clauses": "partner_contracts",
    "partner_notifications": "partner_notifications",
    # Requests from the agency's own website (website_keys hold secrets: not announced).
    "website_enquiries": "website_enquiries",
    # Corporate clients: the company, its contacts, documents and staff drivers.
    "companies": "companies",
    "company_contacts": "companies",
    "company_documents": "companies",
    "company_members": "companies",
    "company_terms": "companies",
}

# Short keys keep payloads small: kind, id, tenant, client, partner, booking, user.
_COLUMNS = {"t": "tenant_id", "c": "client_id", "p": "partner_id", "b": "booking_id", "u": "user_id"}


def describe(obj: Any) -> dict[str, Any] | None:
    """The notice for one ORM object, or None when its table isn't tracked.

    Reads only values already loaded on the object, so it never triggers a
    database load in the middle of a flush.
    """
    table = getattr(getattr(obj, "__table__", None), "name", None)
    kind = TRACKED.get(table or "")
    if kind is None:
        return None
    state = inspect(obj)
    loaded = state.dict
    keys = state.mapper.primary_key
    # New rows get their identity only after the flush; their id is already in the row values.
    row_id = loaded.get(state.mapper.get_property_by_column(keys[0]).key) if len(keys) == 1 else None
    if row_id is None and state.identity and len(state.identity) == 1:
        row_id = state.identity[0]
    notice: dict[str, Any] = {"k": kind, "id": row_id}
    for short, column in _COLUMNS.items():
        value = loaded.get(column)
        if value is not None:
            notice[short] = value
    if table == "tenants" and row_id is not None:
        notice["t"] = row_id
    return notice


def collect(session: Session) -> list[dict[str, Any]]:
    """Notices for everything this flush added, really changed or deleted."""
    seen: dict[tuple, dict[str, Any]] = {}
    changed = [o for o in session.dirty if session.is_modified(o, include_collections=False)]
    for obj in (*session.new, *changed, *session.deleted):
        notice = describe(obj)
        if notice is not None:
            seen[(notice["k"], notice["id"], notice.get("t"))] = notice
    rows = list(seen.values())
    if len(rows) > _MAX_ROWS:
        per_kind: dict[tuple, dict[str, Any]] = {}
        for row in rows:
            key = (row["k"], row.get("t"))
            per_kind[key] = {"k": row["k"], "id": None, **({"t": row["t"]} if "t" in row else {})}
        rows = list(per_kind.values())
    return rows


def payloads(rows: list[dict[str, Any]]) -> list[str]:
    """Split notices into NOTIFY payloads below the size limit."""
    out: list[str] = []
    batch: list[dict[str, Any]] = []
    for row in rows:
        candidate = json.dumps(batch + [row], separators=(",", ":"), default=str)
        if batch and len(candidate) > _MAX_PAYLOAD:
            out.append(json.dumps(batch, separators=(",", ":"), default=str))
            batch = []
        batch.append(row)
    if batch:
        out.append(json.dumps(batch, separators=(",", ":"), default=str))
    return out


@event.listens_for(Session, "after_flush")
def _announce_flush(session: Session, _flush_context: Any) -> None:
    if session.info.get("realtime_off"):
        return
    try:
        rows = collect(session)
        if not rows:
            return
        connection = session.connection()
        for payload in payloads(rows):
            connection.execute(text("SELECT pg_notify(:channel, :payload)"), {"channel": CHANNEL, "payload": payload})
    except Exception:  # never let a live-update notice break a save
        logger.exception("realtime: could not queue change notice")
