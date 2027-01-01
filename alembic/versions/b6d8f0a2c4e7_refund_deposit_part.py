"""Refunds say how much of them was deposit money, so earnings can leave it out.

- refunds.deposit_part: the part of the row's amount that came from the deposit
  (0 to amount). Earnings take money paid back off, except deposit money going home
  (deposits are held, not earned), and count deposit money the agency kept
  (app/services/earnings.py, user decision 2027-01-01).
- Existing rows are filled in with the rule the app uses from now on
  (app/services/refund_decisions.py split_deposit_part): per booking, oldest first,
  money paid back goes against the deposit first, a decision to keep against the
  booking first, each never beyond what that pot owed back. Only bookings with a
  deposit invoice can have a deposit part; every other row stays 0.

Additive only: no existing value changes. Downgrade drops the column.

Revision ID: b6d8f0a2c4e7
Revises: a4c6e8f0b2d5
Create Date: 2027-01-01
"""
from decimal import Decimal

import sqlalchemy as sa
from alembic import op

revision = "b6d8f0a2c4e7"
down_revision = "a4c6e8f0b2d5"
branch_labels = None
depends_on = None

ZERO = Decimal(0)


def split(booking_charged, booking_received, deposit_asked, deposit_received, settled_total, settled_deposit, amount, kind):
    """Same as app/services/refund_decisions.split_deposit_part (kept here so the migration never changes)."""
    b = booking_charged - booking_received
    d = deposit_asked - deposit_received
    booking_back = max(ZERO, -b)
    deposit_back = max(ZERO, -d - max(ZERO, b))
    deposit_left = max(ZERO, deposit_back - settled_deposit)
    booking_left = max(ZERO, booking_back - (settled_total - settled_deposit))
    if kind == "paid":
        return min(amount, deposit_left)
    return min(max(ZERO, amount - booking_left), deposit_left)


def upgrade() -> None:
    op.execute("SELECT set_config('app.is_system', 'true', true)")
    op.add_column(
        "refunds",
        sa.Column("deposit_part", sa.Numeric(12, 2), nullable=False, server_default="0"),
    )
    op.create_check_constraint(
        "ck_refunds_deposit_part", "refunds", "deposit_part >= 0 AND deposit_part <= amount"
    )

    bind = op.get_bind()
    bookings = bind.execute(
        sa.text(
            """
            SELECT DISTINCT r.booking_id
              FROM refunds r
              JOIN invoices i ON i.booking_id = r.booking_id AND i.tenant_id = r.tenant_id
             WHERE r.status = 'completed' AND r.booking_id IS NOT NULL
               AND i.doc_type = 'invoice' AND i.invoice_kind = 'deposit'
            """
        )
    ).scalars().all()
    for booking_id in bookings:
        inv = bind.execute(
            sa.text(
                """
                SELECT i.doc_type, i.invoice_kind, i.status, COALESCE(i.amount_due, 0) AS due,
                       COALESCE(i.amount_paid, 0) AS paid
                  FROM invoices i JOIN bookings b ON b.id = i.booking_id AND b.tenant_id = i.tenant_id
                 WHERE i.booking_id = :b
                """
            ),
            {"b": booking_id},
        ).all()
        real = [r for r in inv if r.doc_type == "invoice"]
        live = [r for r in real if r.status != "void"]
        charged = sum((Decimal(r.due) for r in live), ZERO)
        deposit_asked = sum((Decimal(r.due) for r in live if r.invoice_kind == "deposit"), ZERO)
        received = sum((Decimal(r.paid) for r in inv), ZERO)
        deposit_received = sum((Decimal(r.paid) for r in real if r.invoice_kind == "deposit"), ZERO)

        settled_total = settled_deposit = ZERO
        rows = bind.execute(
            sa.text(
                "SELECT id, kind, amount FROM refunds WHERE booking_id = :b AND status = 'completed' "
                "ORDER BY paid_at, id"
            ),
            {"b": booking_id},
        ).all()
        for row in rows:
            amount = Decimal(row.amount)
            part = split(
                charged - deposit_asked, received - deposit_received, deposit_asked, deposit_received,
                settled_total, settled_deposit, amount, row.kind,
            )
            if part > 0:
                bind.execute(sa.text("UPDATE refunds SET deposit_part = :p WHERE id = :id"), {"p": part, "id": row.id})
            settled_total += amount
            settled_deposit += part


def downgrade() -> None:
    op.drop_constraint("ck_refunds_deposit_part", "refunds", type_="check")
    op.drop_column("refunds", "deposit_part")
