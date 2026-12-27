"""Shared-link previews (GET /link-preview/{kind}/{token}): the agency's name and
the document number, nothing private, and nothing created or changed by the
chat app's preview robot. Needs a THROWAWAY Postgres: see tests/_realdb.py.
"""
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
import pytest_asyncio
from fastapi import Request

from _realdb import fresh_database, requires_test_db

pytestmark = [pytest.mark.asyncio, requires_test_db]
NOW = datetime.now(timezone.utc)
LATER = NOW + timedelta(days=5)


def _request() -> Request:
    return Request({"type": "http", "method": "GET", "path": "/", "headers": [], "client": ("127.0.0.1", 1)})


@pytest_asyncio.fixture
async def db():
    import app.models.airport_transfer  # noqa: F401  (Booking refers to it by name)

    tables = ["tenants", "clients", "vehicles", "bookings", "contracts", "invoices", "quotations"]
    async with fresh_database(tables, autoflush=False) as (session, _engine):
        from app.models.bookings import Booking, BookingStatus
        from app.models.clients import Client, ClientStatus
        from app.models.contracts import Contract, ContractStatus
        from app.models.invoices import Invoice, InvoiceStatus
        from app.models.quotations import Quotation, QuotationStatus
        from app.models.tenants import Tenant
        from app.models.vehicles import Vehicle

        session.add_all([
            Tenant(id=1, name="Royride Car Hire", email="agency1@example.test"),
            Tenant(id=2, name="Other Agency", email="agency2@example.test"),
        ])
        await session.commit()
        session.add(Client(id=1, tenant_id=1, status=ClientStatus.active, first_name="Jane", last_name="Client",
                           full_name="Jane Client", phone="+254700000001", id_type="national_id", id_number="ID1"))
        session.add(Vehicle(id=1, tenant_id=1, make="Toyota", model="Prado", year=2020, plate_number="KAA 001A"))
        await session.commit()
        session.add(Booking(id=1, booking_number="B1", tenant_id=1, client_id=1, vehicle_id=1,
                            status=BookingStatus.confirmed, start_date=NOW, end_date=LATER,
                            total_amount=Decimal("9000")))
        session.add(Booking(id=2, booking_number="B2", tenant_id=1, client_id=1, vehicle_id=1,
                            status=BookingStatus.completed, start_date=NOW - timedelta(days=20),
                            end_date=NOW - timedelta(days=15), total_amount=Decimal("9000")))
        await session.commit()
        session.add_all([
            # A draft contract with no invoice link yet: opening the real contract
            # page would create one. The preview must not.
            Contract(id=1, booking_id=1, tenant_id=1, contract_number="CTR-0007", status=ContractStatus.draft,
                     share_token="contract-ok", share_token_expires_at=LATER),
            Contract(id=2, booking_id=2, tenant_id=1, contract_number="CTR-0008", status=ContractStatus.draft,
                     share_token="contract-old", share_token_expires_at=NOW - timedelta(days=1)),
            Invoice(id=1, tenant_id=1, booking_id=1, invoice_number="INV-0042", status=InvoiceStatus.draft,
                    amount_due=Decimal("9000"), amount_paid=Decimal("0"), due_date=LATER,
                    share_token="invoice-ok", share_token_expires_at=LATER),
            Invoice(id=2, tenant_id=1, booking_id=1, invoice_number="INV-0043", status=InvoiceStatus.void,
                    amount_due=Decimal("100"), amount_paid=Decimal("0"), due_date=LATER,
                    share_token="invoice-void", share_token_expires_at=LATER),
            Invoice(id=3, tenant_id=1, booking_id=1, invoice_number="QUO-0009", doc_type="quotation",
                    status=InvoiceStatus.sent, amount_due=Decimal("500"), amount_paid=Decimal("0"),
                    due_date=LATER, share_token="invoice-quote", share_token_expires_at=LATER),
            Quotation(id=1, tenant_id=1, vehicle_id=1, quotation_number="Q-0003", status=QuotationStatus.sent,
                      client_name="Jane Client", client_phone="+254700000001", pickup_at=NOW,
                      scheduled_return_at=LATER, daily_rate=Decimal("3000"), amount_due=Decimal("9000"),
                      share_token="quote-ok", share_token_expires_at=LATER),
        ])
        await session.commit()
        yield session


async def _preview(db, kind, token):
    from app.routers.link_previews import link_preview

    return await link_preview(_request(), kind, token, db=db)


async def test_each_link_gets_its_agency_and_number(db):
    out = await _preview(db, "invoice", "invoice-ok")
    assert (out.kind, out.agency_name, out.number) == ("invoice", "ROYRIDE CAR HIRE", "INV-0042")  # names are saved in capitals

    out = await _preview(db, "contract", "contract-ok")
    assert (out.kind, out.agency_name, out.number) == ("contract", "ROYRIDE CAR HIRE", "CTR-0007")

    out = await _preview(db, "quotation", "quote-ok")
    assert (out.kind, out.agency_name, out.number) == ("quotation", "ROYRIDE CAR HIRE", "Q-0003")


async def test_a_quotation_sent_as_an_invoice_link_says_quotation(db):
    out = await _preview(db, "invoice", "invoice-quote")
    assert (out.kind, out.number) == ("quotation", "QUO-0009")


async def test_nothing_private_is_returned(db):
    out = await _preview(db, "invoice", "invoice-ok")
    assert set(out.model_dump()) == {"kind", "agency_name", "number"}


async def test_unknown_expired_and_voided_links_are_refused(db):
    from app.core.errors import AppException

    for kind, token in (("invoice", "nope"), ("contract", "contract-old"), ("invoice", "invoice-void"),
                        ("quotation", "nope")):
        with pytest.raises(AppException):
            await _preview(db, kind, token)
        await db.rollback()


async def test_the_preview_changes_nothing(db):
    from sqlalchemy import func, select

    from app.models.contracts import Contract
    from app.models.invoices import Invoice, InvoiceStatus

    await _preview(db, "contract", "contract-ok")
    await _preview(db, "invoice", "invoice-ok")
    await db.rollback()

    invoice = (await db.execute(select(Invoice).where(Invoice.id == 1))).scalars().one()
    assert invoice.status == InvoiceStatus.draft and invoice.share_token == "invoice-ok"
    assert (await db.execute(select(func.count()).select_from(Invoice))).scalar() == 3
    assert (await db.execute(select(func.count()).select_from(Contract))).scalar() == 2
