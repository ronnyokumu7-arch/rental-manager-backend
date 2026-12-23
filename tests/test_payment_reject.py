"""Rejecting a payment the client reported: it becomes a failed record, the
invoice is untouched, the client may report again, only pending reports can be
rejected, and never another agency's. Also: the Vault's payment list loads.
Needs a THROWAWAY Postgres: see tests/_realdb.py.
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
    return Request({"type": "http", "method": "POST", "path": "/", "headers": [], "client": ("127.0.0.1", 1)})


def _staff(tenant_id: int):
    from app.models.users import UserRole

    return SimpleNamespace(id=tenant_id * 100, role=UserRole.tenant_staff, tenant_id=tenant_id)


@pytest_asyncio.fixture
async def db():
    import app.models.airport_transfer  # noqa: F401  (Booking refers to it by name)

    tables = ["tenants", "users", "clients", "vehicles", "bookings", "invoices", "payments", "activity_logs"]
    async with fresh_database(tables) as (session, _engine):
        from app.models.bookings import Booking, BookingStatus
        from app.models.clients import Client, ClientStatus
        from app.models.invoices import Invoice, InvoiceStatus
        from app.models.payments import Payment, PaymentMethod, PaymentStatus
        from app.models.tenants import Tenant
        from app.models.users import User, UserRole
        from app.models.vehicles import Vehicle

        session.add(Tenant(id=1, name="Agency 1", email="agency1@example.test"))
        session.add(Tenant(id=2, name="Agency 2", email="agency2@example.test"))
        await session.commit()
        session.add(User(id=100, tenant_id=1, full_name="Mary Staff", email="mary@example.test",
                         password_hash="x", role=UserRole.tenant_staff))
        session.add(Client(id=1, tenant_id=1, status=ClientStatus.active, first_name="Jane", last_name="W",
                           full_name="Jane W", phone="+254700000001", id_type="national_id", id_number="ID1"))
        session.add(Vehicle(id=1, tenant_id=1, make="Toyota", model="Axio", year=2018, plate_number="KAA 001A"))
        await session.commit()
        session.add(Booking(id=1, booking_number="B1", tenant_id=1, client_id=1, vehicle_id=1,
                            status=BookingStatus.confirmed, start_date=NOW + timedelta(days=2),
                            end_date=NOW + timedelta(days=5), total_amount=Decimal("9000")))
        await session.commit()
        session.add(Invoice(id=1, tenant_id=1, booking_id=1, invoice_number="INV1", status=InvoiceStatus.partially_paid,
                            amount_due=Decimal("9000"), amount_paid=Decimal("3000"), due_date=NOW + timedelta(days=1)))
        await session.commit()
        session.add_all([
            Payment(id=1, invoice_id=1, tenant_id=1, amount=Decimal("3000"), method=PaymentMethod.mpesa,
                    reference="GOOD1", status=PaymentStatus.completed, paid_at=NOW),
            Payment(id=2, invoice_id=1, tenant_id=1, amount=Decimal("6000"), method=PaymentMethod.mpesa,
                    reference="FAKE2", status=PaymentStatus.pending, notes="Self-reported by client."),
        ])
        await session.commit()
        yield session


async def test_reject_a_reported_payment(db):
    from app.models.activity_log import ActivityLog
    from app.models.invoices import Invoice
    from app.models.payments import Payment
    from app.routers.payment.actions import reject_payment
    from app.schemas.payment import PaymentReject

    out = await reject_payment(_request(), 2, PaymentReject(reason="  Not on our M-Pesa statement "), db=db,
                               current_user=_staff(1))
    from app.schemas.payment import PaymentOut

    PaymentOut.model_validate(out)  # the reply the server sends must build without lazy loading
    assert out.status.value == "failed"
    assert out.notes.endswith("Not accepted by the agency: Not on our M-Pesa statement")

    db.expire_all()
    invoice = await db.get(Invoice, 1)
    assert (invoice.amount_paid, invoice.status.value) == (Decimal("3000"), "partially_paid")
    pending = [p for p in (await db.execute(Payment.__table__.select())).all() if p.status == "pending"]
    assert pending == []  # the client may report a payment again
    logs = (await db.execute(ActivityLog.__table__.select())).all()
    assert [(l.action, l.target_type, l.target_id) for l in logs] == [("payment_failed", "payment", 2)]


async def test_only_reported_payments_can_be_rejected(db):
    from app.core.errors import AppException
    from app.routers.payment.actions import reject_payment
    from app.schemas.payment import PaymentReject

    with pytest.raises(AppException):
        await reject_payment(_request(), 1, PaymentReject(reason="oops"), db=db, current_user=_staff(1))


async def test_another_agency_cannot_reject(db):
    from app.core.errors import AppException
    from app.models.payments import Payment
    from app.routers.payment.actions import reject_payment
    from app.schemas.payment import PaymentReject

    with pytest.raises(AppException):
        await reject_payment(_request(), 2, PaymentReject(reason="not mine"), db=db, current_user=_staff(2))
    db.expire_all()
    assert (await db.get(Payment, 2)).status.value == "pending"


async def test_vault_payment_list_loads(db):
    from app.routers.vault.payments import list_vault_payments

    out = await list_vault_payments(_request(), search=None, page=1, page_size=50, db=db, current_user=_staff(1))
    items = out["items"] if isinstance(out, dict) else out.items
    assert [p["id"] if isinstance(p, dict) else p.id for p in items] == [1]
