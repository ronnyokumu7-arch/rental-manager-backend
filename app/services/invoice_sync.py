"""
Invoice → booking: what a changed invoice total means for its booking.

The new total is what the client pays. The booking keeps the price it was made
with (total_amount, computed_total) and its daily rate, so every breakdown can
show the original price next to the new one (user decision 2026-12-31). Only the
note that the price was changed by hand lands on the booking.

The caller commits: this only changes in-memory state.
"""
from __future__ import annotations

from decimal import Decimal
from typing import Any

from app.models.invoices import Invoice


def note_price_change(booking: Any, invoice: Invoice, original: Decimal) -> None:
    changed = Decimal(invoice.amount_due or 0) != Decimal(original)
    booking.manually_adjusted = changed
    booking.price_note = f"Price adjusted via invoice {invoice.invoice_number}" if changed else None
