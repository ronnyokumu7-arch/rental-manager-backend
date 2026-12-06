import os
from datetime import datetime, timezone
from decimal import Decimal

import pytest
from pydantic import ValidationError

os.environ.setdefault("SECRET_KEY", "test-secret-key-for-schema-validation-only")
os.environ.setdefault("ENCRYPTION_KEY", "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=")
os.environ.setdefault(
    "DATABASE_URL",
    "postgresql+asyncpg://test:test@localhost:5432/invoice_schema_test",
)

from app.schemas.invoice import InvoiceCreate, InvoiceUpdate
from app.routers.booking.invoices import GenerateInvoicePayload
from app.services.invoices import calculate_invoice_adjustment, calculate_invoice_discount

VALID_DUE_DATE = datetime(2026, 1, 1, tzinfo=timezone.utc)


@pytest.mark.parametrize(
    "model,payload",
    [
        (InvoiceCreate, {"booking_id": 1, "due_date": VALID_DUE_DATE}),
        (InvoiceUpdate, {}),
    ],
)
@pytest.mark.parametrize(
    "discount_percent",
    [Decimal("0"), Decimal("12.50"), Decimal("12.121212"), Decimal("100")],
)
def test_invoice_discount_percent_accepts_percentage_range(model, payload, discount_percent):
    invoice = model(**payload, discount_percent=discount_percent)

    assert invoice.discount_percent == discount_percent


@pytest.mark.parametrize(
    "model,payload",
    [
        (InvoiceCreate, {"booking_id": 1, "due_date": VALID_DUE_DATE}),
        (InvoiceUpdate, {}),
    ],
)
@pytest.mark.parametrize("discount_percent", [Decimal("-0.01"), Decimal("100.01")])
def test_invoice_discount_percent_rejects_out_of_range_values(model, payload, discount_percent):
    with pytest.raises(ValidationError):
        model(**payload, discount_percent=discount_percent)


@pytest.mark.parametrize(
    "model,payload",
    [
        (InvoiceCreate, {"booking_id": 1, "due_date": VALID_DUE_DATE}),
        (InvoiceUpdate, {}),
    ],
)
def test_invoice_discount_percent_rejects_more_than_six_decimal_places(model, payload):
    with pytest.raises(ValidationError):
        model(**payload, discount_percent=Decimal("12.1234567"))


def test_generate_invoice_payload_accepts_an_adjusted_total():
    payload = GenerateInvoicePayload(adjusted_total=Decimal("14500.00"))

    assert payload.adjusted_total == Decimal("14500.00")


@pytest.mark.parametrize(
    "gross_total,discount_percent,expected_due,expected_discount",
    [
        ("16500.00", "10", "14850.00", "1650.00"),
        ("100.00", "0", "100.00", "0.00"),
        ("100.00", "100", "0.00", "100.00"),
        ("10.05", "50", "5.02", "5.03"),
    ],
)
def test_invoice_discount_calculation(gross_total, discount_percent, expected_due, expected_discount):
    amount_due, discount_amount = calculate_invoice_discount(
        Decimal(gross_total), Decimal(discount_percent)
    )

    assert amount_due == Decimal(expected_due)
    assert discount_amount == Decimal(expected_discount)


def test_invoice_adjustment_derives_exact_discount_from_adjusted_total():
    amount_due, discount_amount, discount_percent = calculate_invoice_adjustment(
        Decimal("16500.00"),
        Decimal("14500.00"),
    )

    assert amount_due == Decimal("14500.00")
    assert discount_amount == Decimal("2000.00")
    assert discount_percent == Decimal("12.121212")


def test_invoice_adjustment_does_not_create_discount_for_a_higher_total():
    amount_due, discount_amount, discount_percent = calculate_invoice_adjustment(
        Decimal("16500.00"),
        Decimal("17000.00"),
    )

    assert amount_due == Decimal("17000.00")
    assert discount_amount == Decimal("0.00")
    assert discount_percent == Decimal("0.000000")
