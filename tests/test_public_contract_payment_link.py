import os
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace

os.environ.setdefault("SECRET_KEY", "test-secret-key-for-public-contract-test")
os.environ.setdefault("ENCRYPTION_KEY", "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=")
os.environ.setdefault(
    "DATABASE_URL",
    "postgresql+asyncpg://test:test@localhost:5432/public_contract_test",
)

from app.models.invoices import InvoiceStatus
from app.routers.contract.public import _ensure_public_invoice_payment_link


def make_invoice(*, status, amount_due, amount_paid, share_token=None, expires_at=None):
    return SimpleNamespace(
        status=status,
        amount_due=Decimal(amount_due),
        amount_paid=Decimal(amount_paid),
        share_token=share_token,
        share_token_expires_at=expires_at,
    )


def test_unpaid_draft_invoice_gets_a_30_day_payment_link_and_is_sent():
    now = datetime(2026, 12, 7, tzinfo=timezone.utc)
    invoice = make_invoice(
        status=InvoiceStatus.draft,
        amount_due="11500.00",
        amount_paid="0.00",
    )

    token, changed = _ensure_public_invoice_payment_link(invoice, now)

    assert token
    assert changed
    assert invoice.status == InvoiceStatus.sent
    assert invoice.share_token_expires_at == now + timedelta(days=30)


def test_fully_paid_invoice_does_not_get_a_payment_link():
    invoice = make_invoice(
        status=InvoiceStatus.paid,
        amount_due="11500.00",
        amount_paid="11500.00",
    )

    token, changed = _ensure_public_invoice_payment_link(
        invoice,
        datetime(2026, 12, 7, tzinfo=timezone.utc),
    )

    assert token is None
    assert not changed
    assert invoice.share_token is None


def test_partially_paid_invoice_keeps_its_current_payment_link():
    now = datetime(2026, 12, 7, tzinfo=timezone.utc)
    expiry = now + timedelta(days=10)
    invoice = make_invoice(
        status=InvoiceStatus.partially_paid,
        amount_due="11500.00",
        amount_paid="3000.00",
        share_token="current-token",
        expires_at=expiry,
    )

    token, changed = _ensure_public_invoice_payment_link(invoice, now)

    assert token == "current-token"
    assert not changed
    assert invoice.share_token_expires_at == expiry
