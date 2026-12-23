"""The agency's client summary: billed, paid, owed and overdue from real invoices,
trip counts from bookings, and no other agency's numbers. Needs a THROWAWAY
Postgres: see tests/_realdb.py.
"""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace

import pytest
import pytest_asyncio
from fastapi import Request

from _realdb import fresh_database, requires_test_db

pytestmark = [pytest.mark.asyncio, requires_test_db]
NOW = datetime.now(timezone.utc)


def _request() -> Request:
    return Request({"type": "http", "method": "GET", "path": "/", "headers": [], "client": ("127.0.0.1", 1)})


def _staff(tenant_id: int):
    from app.models.users import UserRole

    return SimpleNamespace(id=tenant_id * 100, role=UserRole.tenant_staff, tenant_id=tenant_id)


@pytest_asyncio.fixture
async def db():
    import app.models.airport_transfer  # noqa: F401  (Booking refers to it by name)

    async with fresh_database(["tenants", "clients", "vehicles", "bookings", "invoices"]) as (session, _engine):
        from app.models.bookings import Booking, BookingStatus
        from app.models.clients import Client, ClientStatus
        from app.models.invoices import Invoice, InvoiceStatus
        from app.models.tenants import Tenant
        from app.models.vehicles import Vehicle

        for t in (1, 2):
            session.add(Tenant(id=t, name=f"Agency {t}", email=f"agency{t}@example.test"))
        await session.commit()
        for cid, t in ((1, 1), (2, 2)):
            session.add(Client(id=cid, tenant_id=t, status=ClientStatus.active, first_name="C", last_name=str(cid),
                               full_name=f"C {cid}", phone=f"+25470000000{cid}", id_type="national_id", id_number=f"ID{cid}"))
            session.add(Vehicle(id=cid, tenant_id=t, make="Toyota", model="Axio", year=2018, plate_number=f"KAA 00{cid}A"))
        await session.commit()

        def booking(bid, cid, t, status, days_from_now):
            start = NOW + timedelta(days=days_from_now)
            return Booking(id=bid, booking_number=f"B{bid}", tenant_id=t, client_id=cid, vehicle_id=cid, status=status,
                           start_date=start, end_date=start + timedelta(days=3), total_amount=Decimal("9000"))

        session.add_all([
            booking(1, 1, 1, BookingStatus.completed, -40),
            booking(2, 1, 1, BookingStatus.completed, -20),
            booking(3, 1, 1, BookingStatus.confirmed, 10),
            booking(4, 1, 1, BookingStatus.cancelled, 5),
            booking(5, 2, 2, BookingStatus.completed, -10),
        ])
        await session.commit()

        def invoice(iid, bid, t, status, due, paid, due_in_days=7, doc="invoice"):
            return Invoice(id=iid, tenant_id=t, booking_id=bid, invoice_number=f"INV{iid}", status=status, doc_type=doc,
                           amount_due=Decimal(due), amount_paid=Decimal(paid), due_date=NOW + timedelta(days=due_in_days))

        session.add_all([
            invoice(1, 1, 1, InvoiceStatus.paid, "9000", "9000"),
            invoice(2, 2, 1, InvoiceStatus.partially_paid, "9000", "4000", due_in_days=-3),  # 5000 owed, overdue
            invoice(3, 3, 1, InvoiceStatus.sent, "9000", "0"),  # 9000 owed, not due yet
            invoice(4, 4, 1, InvoiceStatus.void, "9000", "0"),  # ignored
            invoice(5, 3, 1, InvoiceStatus.draft, "1000", "0"),  # ignored
            invoice(6, 3, 1, InvoiceStatus.sent, "2000", "0", doc="quotation"),  # ignored
            invoice(7, 5, 2, InvoiceStatus.sent, "7777", "0"),  # other agency
        ])
        await session.commit()
        yield session


async def test_money_and_trips(db):
    from app.routers.client.summary import client_summary

    out = await client_summary(_request(), 1, db=db, current_user=_staff(1))
    assert (out.billed, out.paid, out.owed, out.overdue, out.open_invoices) == (27000, 13000, 14000, 5000, 2)
    assert (out.trips_completed, out.trips_upcoming, out.trips_active) == (2, 1, 0)
    assert out.first_trip_at < out.last_trip_at


async def test_another_agency_gets_nothing(db):
    from app.core.errors import AppException
    from app.routers.client.summary import client_summary

    with pytest.raises(AppException):
        await client_summary(_request(), 1, db=db, current_user=_staff(2))
