"""Activity entries get missing client, booking and contract details filled in when read."""
from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace

import pytest

from app.models.payments import PaymentMethod
from app.schemas.activity_log import ActivityLogOut
from app.services.activity_logs.enrich import enrich_activity


class Result:
    def __init__(self, rows):
        self.rows = rows

    def scalars(self):
        return self

    def all(self):
        return self.rows


class Session:
    """Answers the payment query first, then the contract query, then the booking query."""

    def __init__(self, *answers):
        self.answers = list(answers)

    async def execute(self, _statement):
        return Result(self.answers.pop(0))


def log(id_, action, target_id, tenant_id=1, summary=None):
    return ActivityLogOut(
        id=id_,
        tenant_id=tenant_id,
        action=action,
        label=action,
        target_type=(
            "payment" if action == "payment_received"
            else "contract" if action.startswith("contract")
            else "booking"
        ),
        target_id=target_id,
        summary=summary or {},
        priority=2,
        created_at=datetime.now(timezone.utc),
    )


def booking(tenant_id=1):
    client = SimpleNamespace(full_name="Joseph Abiero", phone="+254713949914")
    return SimpleNamespace(id=30, tenant_id=tenant_id, booking_number="BK-1030", client=client)


@pytest.mark.asyncio
async def test_fills_payment_and_contract_details_without_overwriting():
    invoice = SimpleNamespace(invoice_number="INV-0007", booking=booking())
    payment = SimpleNamespace(
        id=5, tenant_id=1, currency_code="KES", amount=Decimal("5000"),
        reference="QWE123", method=PaymentMethod.mpesa, invoice=invoice,
    )
    contract = SimpleNamespace(id=9, tenant_id=1, contract_number="CT-0009", booking=booking())
    pay = log(1, "payment_received", 5, summary={"reference": "KEPT"})
    signed = log(2, "contract_signed", 9)

    await enrich_activity(Session([payment], [contract]), [pay, signed])

    assert pay.summary["client_name"] == "Joseph Abiero"
    assert "client_is_company" not in pay.summary  # a private booking
    assert pay.summary["amount"] == "KES 5,000.00"
    assert pay.summary["reference"] == "KEPT"  # stored value wins
    assert pay.summary["booking_id"] == 30
    assert pay.summary["invoice_number"] == "INV-0007"
    assert signed.summary["contract_number"] == "CT-0009"
    assert signed.summary["booking_number"] == "BK-1030"
    assert signed.summary["client_phone"] == "+254713949914"


@pytest.mark.asyncio
async def test_company_payment_names_the_company_and_contract_the_driver():
    trip = booking()
    trip.company_id = 4
    trip.company = SimpleNamespace(id=4, tenant_id=1, name="Savanna Foods Kenya Limited", phone="+254700000004",
                                   tax_id=None, email=None, contacts=[])
    payment = SimpleNamespace(
        id=5, tenant_id=1, currency_code="KES", amount=Decimal("5000"), reference="QWE123",
        method=PaymentMethod.mpesa, invoice=SimpleNamespace(invoice_number="INV-0007", booking=trip),
    )
    contract = SimpleNamespace(id=9, tenant_id=1, contract_number="CT-0009", booking=trip)
    pay, signed = log(1, "payment_received", 5), log(2, "contract_signed", 9)

    await enrich_activity(Session([payment], [contract]), [pay, signed])

    assert pay.summary["client_name"] == "Savanna Foods Kenya Limited"
    assert pay.summary["client_is_company"] is True
    assert pay.summary["client_phone"] == "+254700000004"
    assert signed.summary["client_name"] == "Joseph Abiero"
    assert "client_is_company" not in signed.summary


@pytest.mark.asyncio
async def test_never_reads_another_agencys_records():
    contract = SimpleNamespace(id=9, tenant_id=2, contract_number="CT-OTHER", booking=booking(2))
    entry = log(1, "contract_sent", 9, tenant_id=1)

    await enrich_activity(Session([contract]), [entry])

    assert entry.summary == {}


@pytest.mark.asyncio
async def test_other_entries_cause_no_queries():
    entry = log(1, "partner_invited", 3)
    await enrich_activity(Session(), [entry])  # Session() would fail if queried
    assert entry.summary == {}


def booked_car(tenant_id=1):
    car = SimpleNamespace(tenant_id=tenant_id, make="Toyota", model="Prado", plate_number="KDA 123A")
    return SimpleNamespace(**vars(booking(tenant_id)), vehicle=car)


@pytest.mark.asyncio
async def test_fills_booking_details():
    created = log(1, "create_booking", 30, summary={"booking_number": "KEPT"})
    status = log(2, "update_booking_status", 30, summary={"new_status": "active"})

    await enrich_activity(Session([booked_car()]), [created, status])

    assert created.summary["booking_number"] == "KEPT"  # stored value wins
    assert created.summary["client_name"] == "Joseph Abiero"
    assert status.summary["vehicle"] == "Toyota Prado"
    assert status.summary["plate_number"] == "KDA 123A"
    assert status.summary["booking_id"] == 30
    assert status.summary["new_status"] == "active"


@pytest.mark.asyncio
async def test_never_reads_another_agencys_booking():
    entry = log(1, "booking_extend", 30, tenant_id=1)
    await enrich_activity(Session([booked_car(2)]), [entry])
    assert entry.summary == {}
