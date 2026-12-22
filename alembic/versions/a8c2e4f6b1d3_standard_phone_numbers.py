"""Phone numbers already saved are rewritten in the one standard form, +254712345678.

From now on the models store every phone number in that form whatever way it was
typed (app/core/phone.py). This brings the numbers saved before into line, so a
client saved as "0712 345 678" can sign in by typing 0712345678, and every list,
search and contract shows the same form.

Clients and drivers may not share a phone number inside one agency. If an agency
holds the same number twice in different spellings (say "0712345678" and
"+254712345678"), the first record is rewritten and the other is left exactly as
it is and logged, so the deploy never fails on old duplicate records.

The original spellings are not kept, so downgrade changes nothing.

Revision ID: a8c2e4f6b1d3
Revises: e7a9c1d3f5b2
"""
import logging
import re

import sqlalchemy as sa
from alembic import op

revision = "a8c2e4f6b1d3"
down_revision = "e7a9c1d3f5b2"
branch_labels = None
depends_on = None

log = logging.getLogger("alembic.runtime.migration")

# (table, column, max length, unique per agency)
PHONE_COLUMNS = (
    ("clients", "phone", 50, True),
    ("clients", "driver_phone", 30, False),
    ("clients", "next_of_kin_phone", 50, False),
    ("drivers", "phone", 30, True),
    ("users", "phone_number", 30, False),
    ("tenants", "phone_number", 30, False),
    ("tenants", "admin_phone", 30, False),
    ("tenant_profiles", "phone", 30, False),
    ("tenant_profiles", "mpesa_number", 20, False),
    ("tenant_profiles", "airtel_number", 20, False),
    ("client_invites", "expected_phone", 50, False),
    ("quotations", "client_phone", 50, False),
    ("bookings", "client_driver_phone", 30, False),
    ("platform_settings", "platform_phone", 20, False),
    ("partners", "phone_number", 30, False),
    ("partners", "mpesa_phone", 50, False),
)

_HOME = "254"
_HOME_SUBSCRIBER = re.compile(r"[17]\d{8}")


def standard_phone(value):
    """Frozen copy of app.core.phone.normalize_phone as it was at this revision."""
    if value is None:
        return None
    raw = value.strip()
    if not raw:
        return None
    digits = re.sub(r"\D", "", raw)
    if not digits:
        return raw
    international = raw.startswith("+")
    if not international and digits.startswith("00"):
        international, digits = True, digits[2:]
    if international or digits.startswith(_HOME):
        if digits.startswith(_HOME + "0") and len(digits) == 13:
            digits = _HOME + digits[4:]
        return "+" + digits
    if digits.startswith("0"):
        return "+" + _HOME + digits[1:]
    if _HOME_SUBSCRIBER.fullmatch(digits):
        return "+" + _HOME + digits
    return digits


def plan_changes(rows, max_length, unique):
    """rows: (id, tenant_id, value). Returns (changes, kept) where changes are
    (id, old, new) and kept are (id, tenant_id, old, new) left alone because the
    standard form is already used by another record in the same agency."""
    taken = {(tenant, value) for _, tenant, value in rows} if unique else set()
    changes, kept = [], []
    for row_id, tenant, old in sorted(rows, key=lambda r: r[0]):
        new = standard_phone(old)
        if new is None or new == old or len(new) > max_length:
            continue
        if unique:
            if (tenant, new) in taken:
                kept.append((row_id, tenant, old, new))
                continue
            taken.discard((tenant, old))
            taken.add((tenant, new))
        changes.append((row_id, old, new))
    return changes, kept


def standardise(conn) -> None:
    for table, column, max_length, unique in PHONE_COLUMNS:
        tenant_col = "tenant_id" if unique else "NULL"
        rows = conn.execute(sa.text(
            f"SELECT id, {tenant_col}, {column} FROM {table} WHERE {column} IS NOT NULL"
        )).fetchall()
        changes, kept = plan_changes([tuple(r) for r in rows], max_length, unique)
        for row_id, old, new in changes:
            conn.execute(
                sa.text(f"UPDATE {table} SET {column} = :new WHERE id = :id AND {column} = :old"),
                {"id": row_id, "old": old, "new": new},
            )
        if changes:
            log.info("Standard phone numbers: %s.%s rewrote %d", table, column, len(changes))
        for row_id, tenant, old, new in kept:
            log.warning(
                "Standard phone numbers: %s id=%s (agency %s) left as %r: %s is already used "
                "by another record in that agency", table, row_id, tenant, old, new,
            )


def upgrade() -> None:
    # Most of these tables use row-level security; data changes run as the system.
    op.execute("SELECT set_config('app.is_system', 'true', true)")
    standardise(op.get_bind())


def downgrade() -> None:
    # The original spellings were not kept; standard numbers stay standard.
    pass
