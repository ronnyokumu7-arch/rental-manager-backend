"""Invoices discounted down to what was already paid read as paid.

Until now a discount lowered an invoice's total without looking at its status, so an
invoice paid in full after its discount still said "partly paid" (user report
2026-12-30). The code now settles the status when a price changes
(app/services/invoices.py restatus_after_price_change); this fixes the invoices
already caught: open ones (sent, partly paid, overdue) whose payments cover their
total. Drafts and void invoices are left alone; nothing else on the row changes
except paid_at, set only where it is empty (to the newest completed payment, else
now).

Downgrade does nothing: which invoices were changed is not recorded, and putting a
wrong status back would only bring the bug back.

Revision ID: a4c6e8f0b2d5
Revises: f3b5d7e9a1c4
Create Date: 2026-12-30
"""
from alembic import op

revision = "a4c6e8f0b2d5"
down_revision = "f3b5d7e9a1c4"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SELECT set_config('app.is_system', 'true', true)")
    op.execute(
        """
        UPDATE invoices AS i
           SET status = 'paid',
               paid_at = COALESCE(
                   i.paid_at,
                   (SELECT max(p.paid_at) FROM payments p
                     WHERE p.invoice_id = i.id AND p.status = 'completed'),
                   now())
         WHERE i.doc_type = 'invoice'
           AND i.status IN ('sent', 'partially_paid', 'overdue')
           AND i.amount_due > 0
           AND COALESCE(i.amount_paid, 0) >= i.amount_due
        """
    )


def downgrade() -> None:
    pass
