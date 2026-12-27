"""Agency names, people's names, email addresses and websites already saved are rewritten in the standard form.

From now on the models save agency names in capitals, people's names as
John Doe, email addresses in small letters and websites as www.website.com,
however they are typed
(app/core/standard_text.py). This brings the records saved before into line.

Some email columns may not hold the same address twice (staff and agency emails
across the platform, client emails inside one agency). If two records differ only
in capitals, the first is rewritten and the other is left exactly as it is and
logged, so the deploy never fails on old duplicates. Sign-in ignores capitals
either way.

The original spellings are not kept, so downgrade changes nothing.

Revision ID: b7d9f1a3c5e8
Revises: d4b6c8e0a2f3
"""
import logging
import re
from urllib.parse import urlsplit

import sqlalchemy as sa
from alembic import op

revision = "b7d9f1a3c5e8"
down_revision = "d4b6c8e0a2f3"
branch_labels = None
depends_on = None

log = logging.getLogger("alembic.runtime.migration")

# (table, column, rule, max length, unique: None | "platform" | "agency")
COLUMNS = (
    ("users", "email", "email", 255, "platform"),
    ("tenants", "email", "email", 255, "platform"),
    ("tenants", "admin_email", "email", 255, None),
    ("tenant_profiles", "email", "email", 255, None),
    ("agency_requests", "email", "email", 255, None),
    ("drivers", "email", "email", 150, None),
    ("clients", "email", "email", 255, "agency"),
    ("quotations", "client_email", "email", 255, None),
    ("platform_settings", "platform_email", "email", 150, None),
    ("partners", "email", "email", 255, "platform"),
    ("tenants", "name", "name", 150, None),
    ("tenant_profiles", "company_name", "name", 150, None),
    ("agency_requests", "agency_name", "name", 200, None),
    ("tenant_profiles", "website", "website", 255, None),
    ("users", "full_name", "person", 255, None),
    ("tenants", "admin_name", "person", 150, None),
    ("agency_requests", "contact_name", "person", 150, None),
    ("clients", "first_name", "person", 120, None),
    ("clients", "last_name", "person", 120, None),
    ("clients", "full_name", "person", 255, None),
    ("clients", "driver_full_name", "person", 150, None),
    ("clients", "next_of_kin_name", "person", 255, None),
    ("drivers", "full_name", "person", 150, None),
    ("quotations", "client_name", "person", 255, None),
    ("partners", "full_name", "person", 255, None),
    ("bookings", "client_driver_name", "person", 150, None),
)

# Frozen copies of app.core.standard_text as it was at this revision.
_SECOND_LEVEL = {"co", "or", "ac", "go", "ne", "sc", "me", "info", "com", "net", "org", "gov", "edu", "mobi"}


def capital_name(value):
    return None if value is None else " ".join(value.split()).upper()


def person_name(value):
    if value is None:
        return None
    capital = lambda m: m.group(0)[:1].upper() + m.group(0)[1:].lower()
    return " ".join(re.sub(r"[^\W\d_]+", capital, word) for word in value.split())


def standard_email(value):
    return None if value is None else value.strip().lower()


def standard_website(value):
    if value is None:
        return None
    raw = value.strip()
    if not raw:
        return None
    parsed = urlsplit(raw if re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", raw) else f"http://{raw}")
    host = (parsed.hostname or "").strip(".")
    if "." not in host or " " in raw:
        return raw
    parts = host.split(".")
    bare = len(parts) == 2 or (len(parts) == 3 and len(parts[2]) == 2 and parts[1] in _SECOND_LEVEL)
    if not host.startswith("www.") and bare:
        host = f"www.{host}"
    path = parsed.path.rstrip("/")
    return host + path + (f"?{parsed.query}" if parsed.query else "")


RULES = {"email": standard_email, "name": capital_name, "person": person_name, "website": standard_website}


def plan_changes(rows, rule, max_length, unique):
    """rows: (id, tenant_id, value). Returns (changes, kept): changes are (id, old, new);
    kept are (id, tenant_id, old, new) left alone because the new form is already
    used by another record (on the platform, or in the same agency)."""
    scope = (lambda tenant: tenant) if unique == "agency" else (lambda tenant: None)
    taken = {(scope(tenant), value) for _, tenant, value in rows} if unique else set()
    changes, kept = [], []
    for row_id, tenant, old in sorted(rows, key=lambda r: r[0]):
        new = RULES[rule](old)
        if not new or new == old or len(new) > max_length:
            continue
        if unique:
            if (scope(tenant), new) in taken:
                kept.append((row_id, tenant, old, new))
                continue
            taken.discard((scope(tenant), old))
            taken.add((scope(tenant), new))
        changes.append((row_id, old, new))
    return changes, kept


def standardise(conn) -> None:
    for table, column, rule, max_length, unique in COLUMNS:
        tenant_col = "tenant_id" if unique == "agency" else "NULL"
        rows = conn.execute(sa.text(
            f"SELECT id, {tenant_col}, {column} FROM {table} WHERE {column} IS NOT NULL"
        )).fetchall()
        changes, kept = plan_changes([tuple(r) for r in rows], rule, max_length, unique)
        for row_id, old, new in changes:
            conn.execute(
                sa.text(f"UPDATE {table} SET {column} = :new WHERE id = :id AND {column} = :old"),
                {"id": row_id, "old": old, "new": new},
            )
        if changes:
            log.info("Standard %s: %s.%s rewrote %d", rule, table, column, len(changes))
        for row_id, tenant, old, new in kept:
            log.warning(
                "Standard %s: %s id=%s (agency %s) left as %r: %r is already used by another record",
                rule, table, row_id, tenant, old, new,
            )


def upgrade() -> None:
    # Most of these tables use row-level security; data changes run as the system.
    op.execute("SELECT set_config('app.is_system', 'true', true)")
    standardise(op.get_bind())


def downgrade() -> None:
    # The original spellings were not kept; standard values stay standard.
    pass
