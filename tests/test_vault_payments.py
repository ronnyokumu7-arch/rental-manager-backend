"""Vault payments: restoring a voided payment puts its money back on the invoice
(only if it still fits and the invoice isn't void); only void or turned-down
payments can be deleted; restore and delete are for owners and admins only;
never another agency's. Needs a THROWAWAY Postgres: see tests/_realdb.py.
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


def _user(tenant_id: int, role: str = "tenant_admin", owner: bool = False):
    from app.models.users import UserRole

    return SimpleNamespace(id=tenant_id * 100, role=UserRole(role), tenant_id=tenant_id, is_tenant_owner=owner)


@pytest_asyncio.fixture
async def db():
    import app.models.airport_transfer  # noqa: F401  (Booking refers to it by name)

    tables = ["tenants", "users", "clients", "vehicles", "bookings", "invoices", "payments", "activity_logs"]
    async with fresh_database(tables, autoflush=False) as (session, _engine):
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
        session.add(User(id=100, tenant_id=1, full_name="Mary Admin", email="mary@example.test",
                         password_hash="x", role=UserRole.tenant_admin))
        session.add(Client(id=1, tenant_id=1, status=ClientStatus.active, first_name="Jane", last_name="W",
                           full_name="Jane W", phone="+254700000001", id_type="national_id", id_number="ID1"))
        session.add(Vehicle(id=1, tenant_id=1, make="Toyota", model="Axio", year=2018, plate_number="KAA 001A"))
        await session.commit()
        session.add(Booking(id=1, booking_number="B1", tenant_id=1, client_id=1, vehicle_id=1,
                            status=BookingStatus.confirmed, start_date=NOW + timedelta(days=2),
                            end_date=NOW + timedelta(days=5), total_amount=Decimal("9000")))
        await session.commit()
        # Invoice 1: 9000 due, 3000 paid (payment 1). Payment 2 (6000) was voided.
        session.add(Invoice(id=1, tenant_id=1, booking_id=1, invoice_number="INV1", status=InvoiceStatus.partially_paid,
                            amount_due=Decimal("9000"), amount_paid=Decimal("3000"), due_date=NOW + timedelta(days=1)))
        await session.commit()
        session.add_all([
            Payment(id=1, invoice_id=1, tenant_id=1, amount=Decimal("3000"), method=PaymentMethod.mpesa,
                    reference="GOOD1", status=PaymentStatus.completed, paid_at=NOW),
            Payment(id=2, invoice_id=1, tenant_id=1, amount=Decimal("6000"), method=PaymentMethod.mpesa,
                    reference="VOID2", status=PaymentStatus.void, paid_at=NOW),
            Payment(id=3, invoice_id=1, tenant_id=1, amount=Decimal("1000"), method=PaymentMethod.mpesa,
                    reference="FAIL3", status=PaymentStatus.failed),
        ])
        await session.commit()
        yield session


async def _invoice(db):
    from app.models.invoices import Invoice

    db.expire_all()
    return await db.get(Invoice, 1)


async def test_restore_puts_the_money_back(db):
    from app.models.invoices import InvoiceStatus
    from app.routers.vault.payments import restore_vault_payment
    from app.schemas.payment import PaymentOut

    out = await restore_vault_payment(_request(), 2, db=db, current_user=_user(1))
    PaymentOut.model_validate(out)
    assert out.status.value == "completed"
    inv = await _invoice(db)
    assert inv.amount_paid == Decimal("9000")
    assert inv.status == InvoiceStatus.paid and inv.paid_at is not None


async def test_restore_partial_marks_partially_paid(db):
    from app.models.invoices import InvoiceStatus
    from app.models.payments import Payment
    from app.routers.vault.payments import restore_vault_payment

    (await db.get(Payment, 2)).amount = Decimal("2000")
    await db.commit()
    await restore_vault_payment(_request(), 2, db=db, current_user=_user(1, "tenant_staff", owner=True))
    inv = await _invoice(db)
    assert inv.amount_paid == Decimal("5000") and inv.status == InvoiceStatus.partially_paid


async def test_restore_refused_when_it_would_overpay(db):
    from app.core.errors import BadRequestError
    from app.models.invoices import Invoice
    from app.routers.vault.payments import restore_vault_payment

    (await db.get(Invoice, 1)).amount_paid = Decimal("8000")
    await db.commit()
    with pytest.raises(BadRequestError):
        await restore_vault_payment(_request(), 2, db=db, current_user=_user(1))
    assert (await _invoice(db)).amount_paid == Decimal("8000")


async def test_restore_refused_on_void_invoice_or_non_void_payment(db):
    from app.core.errors import BadRequestError
    from app.models.invoices import Invoice, InvoiceStatus
    from app.routers.vault.payments import restore_vault_payment

    with pytest.raises(BadRequestError):  # completed payment: nothing to restore
        await restore_vault_payment(_request(), 1, db=db, current_user=_user(1))
    with pytest.raises(BadRequestError):  # turned-down payment can't be restored either
        await restore_vault_payment(_request(), 3, db=db, current_user=_user(1))
    (await db.get(Invoice, 1)).status = InvoiceStatus.void
    await db.commit()
    with pytest.raises(BadRequestError):
        await restore_vault_payment(_request(), 2, db=db, current_user=_user(1))


async def test_staff_cannot_restore_or_delete(db):
    from app.core.errors import AuthorizationError
    from app.routers.vault.payments import hard_delete_vault_payment, restore_vault_payment

    with pytest.raises(AuthorizationError):
        await restore_vault_payment(_request(), 2, db=db, current_user=_user(1, "tenant_staff"))
    with pytest.raises(AuthorizationError):
        await hard_delete_vault_payment(_request(), 2, db=db, current_user=_user(1, "tenant_staff"))
    assert (await _invoice(db)).amount_paid == Decimal("3000")


async def test_delete_only_void_or_failed(db):
    from app.core.errors import BadRequestError
    from app.models.payments import Payment
    from app.routers.vault.payments import hard_delete_vault_payment

    with pytest.raises(BadRequestError):
        await hard_delete_vault_payment(_request(), 1, db=db, current_user=_user(1))
    await hard_delete_vault_payment(_request(), 2, db=db, current_user=_user(1))
    await hard_delete_vault_payment(_request(), 3, db=db, current_user=_user(1))
    db.expire_all()
    assert await db.get(Payment, 1) is not None
    assert await db.get(Payment, 2) is None and await db.get(Payment, 3) is None
    assert (await _invoice(db)).amount_paid == Decimal("3000")


async def test_other_agency_refused(db):
    from app.core.errors import NotFoundError
    from app.routers.vault.payments import hard_delete_vault_payment, restore_vault_payment

    with pytest.raises(NotFoundError):
        await restore_vault_payment(_request(), 2, db=db, current_user=_user(2))
    with pytest.raises(NotFoundError):
        await hard_delete_vault_payment(_request(), 2, db=db, current_user=_user(2))
