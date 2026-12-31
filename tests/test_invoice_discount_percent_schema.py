import os
from datetime import datetime, timezone
from decimal import Decimal

import pytest
from pydantic import ValidationError

from app.core.errors import BadRequestError

os.environ.setdefault("SECRET_KEY", "test-secret-key-for-schema-validation-only")
os.environ.setdefault("ENCRYPTION_KEY", "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=")
os.environ.setdefault(
    "DATABASE_URL",
    "postgresql+asyncpg://test:test@localhost:5432/invoice_schema_test",
)

from app.schemas.invoice import InvoiceCreate, InvoiceUpdate
from app.routers.booking.invoices import GenerateInvoicePayload
from app.models.invoices import Invoice, InvoiceStatus
from app.services import invoices as invoice_service
from app.services.invoices import (
    apply_booking_change_to_invoice,
    calculate_invoice_adjustment,
    calculate_invoice_discount,
    create_extension_invoice,
)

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
        ("10.05", "50", "5.00", "5.05"),  # to the shilling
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


class InvoiceRows:
    def __init__(self, rows):
        self.rows = rows

    def scalars(self):
        return self

    def all(self):
        return self.rows


class InvoiceUpdateSession:
    def __init__(self, rows):
        self.rows = rows
        self.commits = 0

    async def execute(self, _statement):
        return InvoiceRows(self.rows)

    async def commit(self):
        self.commits += 1

    async def refresh(self, _invoice):
        return None


@pytest.fixture
def no_contract(monkeypatch):
    """These use a made-up session; the contract side is in test_contract_price.py."""
    async def nothing(*_args, **_kwargs):
        return None

    monkeypatch.setattr(invoice_service.contract_versions, "price_before", nothing)
    monkeypatch.setattr(invoice_service.contract_versions, "retire_if_price_changed", nothing)


@pytest.mark.asyncio
async def test_manual_invoice_regeneration_targets_open_extension_invoice(no_contract):
    paid_original = Invoice(
        status=InvoiceStatus.paid,
        invoice_kind="booking",
        amount_due=Decimal("16500.00"),
        amount_paid=Decimal("16500.00"),
    )
    open_extension = Invoice(
        status=InvoiceStatus.sent,
        invoice_kind="extension",
        amount_due=Decimal("3500.00"),
        amount_paid=Decimal("0.00"),
        discount_amount=Decimal("0.00"),
    )
    db = InvoiceUpdateSession([paid_original, open_extension])
    booking = type(
        "BookingSnapshot",
        (),
        {
            "id": 12,
            "tenant_id": 4,
            "total_amount": Decimal("20000.00"),
        },
    )()

    updated = await invoice_service.create_invoice_for_booking(
        booking,
        db,
        adjusted_total=Decimal("3000.00"),
    )

    assert updated is open_extension
    assert open_extension.amount_due == Decimal("3000.00")
    assert open_extension.discount_amount == Decimal("500.00")
    assert db.commits == 1


@pytest.mark.asyncio
async def test_manual_invoice_regeneration_rejects_paid_invoice_without_extension(no_contract):
    paid_invoice = Invoice(
        status=InvoiceStatus.paid,
        invoice_kind="booking",
        amount_due=Decimal("16500.00"),
        amount_paid=Decimal("16500.00"),
    )
    db = InvoiceUpdateSession([paid_invoice])
    booking = type(
        "BookingSnapshot",
        (),
        {
            "id": 12,
            "tenant_id": 4,
            "total_amount": Decimal("16500.00"),
        },
    )()

    with pytest.raises(BadRequestError, match="A paid or void invoice cannot be regenerated"):
        await invoice_service.create_invoice_for_booking(
            booking,
            db,
            adjusted_total=Decimal("15000.00"),
        )

    assert db.commits == 0


def test_booking_extension_preserves_invoice_discount_and_adds_delta():
    invoice = Invoice(
        status=InvoiceStatus.partially_paid,
        invoice_kind="booking",
        amount_due=Decimal("14500.00"),
        amount_paid=Decimal("5000.00"),
        discount_amount=Decimal("2000.00"),
        discount_percent=Decimal("12.121212"),
    )

    apply_booking_change_to_invoice(
        invoice,
        booking_total=Decimal("20000.00"),
        delta=Decimal("3500.00"),
    )

    assert invoice.amount_due == Decimal("18000.00")
    assert invoice.discount_amount == Decimal("2000.00")
    assert invoice.discount_percent == Decimal("10.000000")


def test_extension_invoice_accumulates_only_its_extension_charges():
    invoice = Invoice(
        status=InvoiceStatus.sent,
        invoice_kind="extension",
        amount_due=Decimal("3500.00"),
        amount_paid=Decimal("0.00"),
        discount_amount=Decimal("0.00"),
    )

    apply_booking_change_to_invoice(
        invoice,
        booking_total=Decimal("23500.00"),
        delta=Decimal("3500.00"),
    )

    assert invoice.amount_due == Decimal("7000.00")
    assert invoice.discount_amount == Decimal("0.00")


def test_booking_change_does_not_modify_a_paid_invoice():
    invoice = Invoice(
        status=InvoiceStatus.paid,
        invoice_kind="booking",
        amount_due=Decimal("100.00"),
        amount_paid=Decimal("100.00"),
        discount_amount=Decimal("0.00"),
    )

    with pytest.raises(BadRequestError, match="Only unpaid or partially paid"):
        apply_booking_change_to_invoice(invoice, Decimal("150.00"), Decimal("50.00"))


@pytest.mark.asyncio
async def test_extension_invoice_is_a_separate_invoice_for_only_the_added_amount(monkeypatch):
    class FakeSession:
        def __init__(self):
            self.added = []

        def add(self, invoice):
            self.added.append(invoice)

        async def flush(self):
            return None

    async def invoice_number(*_args):
        return "INV-EXT-1"

    monkeypatch.setattr(invoice_service, "generate_invoice_number", invoice_number)
    db = FakeSession()
    booking = type(
        "BookingSnapshot",
        (),
        {
            "id": 12,
            "tenant_id": 4,
            "currency_code": "KES",
            "end_date": VALID_DUE_DATE,
        },
    )()

    invoice = await create_extension_invoice(booking, db, Decimal("3500.00"))

    assert invoice.invoice_kind == "extension"
    assert invoice.amount_due == Decimal("3500.00")
    assert invoice.booking_id == booking.id
    assert db.added == [invoice]
