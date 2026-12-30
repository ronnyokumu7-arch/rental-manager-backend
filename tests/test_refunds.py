"""Refunds: money paid back is its own record; what is owed back is worked out
from invoices, payments and refunds; you can never pay back more than is owed;
only owners/admins record or undo; never another agency's.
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


def _user(tenant_id: int, role: str = "tenant_admin", owner: bool = False):
    from app.models.users import UserRole

    return SimpleNamespace(id=tenant_id * 100, role=UserRole(role), tenant_id=tenant_id, is_tenant_owner=owner,
                           full_name="Mary Admin")


@pytest_asyncio.fixture
async def db():
    import app.models.airport_transfer  # noqa: F401  (Booking refers to it by name)

    tables = ["tenants", "users", "clients", "vehicles", "bookings", "invoices", "payments", "refunds", "booking_charges",
              "activity_logs", "contracts", "receipt_originals"]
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
        for bid in (1, 2, 3):
            session.add(Booking(id=bid, booking_number=f"B{bid}", tenant_id=1, client_id=1, vehicle_id=1,
                                status=BookingStatus.confirmed, start_date=NOW + timedelta(days=2),
                                end_date=NOW + timedelta(days=5), total_amount=Decimal("9000")))
        await session.commit()
        # Booking 1: paid 9000 in full, then the invoice was voided → 9000 owed back.
        session.add(Invoice(id=1, tenant_id=1, booking_id=1, invoice_number="INV1", status=InvoiceStatus.void,
                            amount_due=Decimal("9000"), amount_paid=Decimal("9000"), due_date=NOW))
        # Booking 2: invoice 9000, paid 9000 → settled, nothing owed back.
        session.add(Invoice(id=2, tenant_id=1, booking_id=2, invoice_number="INV2", status=InvoiceStatus.paid,
                            amount_due=Decimal("9000"), amount_paid=Decimal("9000"), due_date=NOW))
        # Booking 3: only a quotation, paid 9000 on it → price 9000, nothing owed back.
        session.add(Invoice(id=3, tenant_id=1, booking_id=3, invoice_number="Q3", status=InvoiceStatus.paid,
                            doc_type="quotation", amount_due=Decimal("9000"), amount_paid=Decimal("9000"),
                            due_date=NOW))
        await session.commit()
        for pid, inv in ((1, 1), (2, 2), (3, 3)):
            session.add(Payment(id=pid, invoice_id=inv, tenant_id=1, amount=Decimal("9000"),
                                method=PaymentMethod.mpesa, reference=f"P{pid}", status=PaymentStatus.completed,
                                paid_at=NOW))
        # A turned-down report never counts as money received.
        session.add(Payment(id=4, invoice_id=2, tenant_id=1, amount=Decimal("500"), method=PaymentMethod.mpesa,
                            reference="FAKE", status=PaymentStatus.failed))
        await session.commit()
        yield session


async def _money(db, booking_id):
    from app.models.bookings import Booking
    from app.services.booking_money import booking_money

    db.expire_all()
    return await booking_money(db, await db.get(Booking, booking_id))


async def _owed(db, tenant_id=1):
    from app.services.booking_money import refunds_owed

    return {r.booking_id: r.amount for r in await refunds_owed(db, tenant_id)}


async def test_invoice_paid_amount_counts_even_without_payment_rows(db):
    """Older data can show money on an invoice with no payment record behind it."""
    from app.models.invoices import Invoice, InvoiceStatus

    db.add(Invoice(id=9, tenant_id=1, booking_id=2, invoice_number="INV9", status=InvoiceStatus.void,
                   amount_due=Decimal("1000"), amount_paid=Decimal("1000"), due_date=NOW))
    await db.commit()
    assert (await _money(db, 2)).refund_owed == 1000
    assert await _owed(db) == {1: Decimal("9000"), 2: Decimal("1000")}


async def test_money_story_and_owed_list_agree(db):
    m1, m2, m3 = await _money(db, 1), await _money(db, 2), await _money(db, 3)
    assert (m1.charged, m1.received, m1.refund_owed, m1.client_owes) == (0, 9000, 9000, 0)
    assert (m2.refund_owed, m2.client_owes) == (0, 0)
    assert (m3.charged, m3.refund_owed) == (9000, 0)
    assert await _owed(db) == {1: Decimal("9000")}
    assert await _owed(db, 2) == {}


async def test_pay_back_in_two_parts(db):
    from app.core.errors import BadRequestError
    from app.models.activity_log import ActivityLog
    from app.models.payments import Payment, PaymentStatus
    from app.routers.refunds import RefundCreate, record_refund
    from sqlalchemy import select

    with pytest.raises(BadRequestError):  # more than is owed
        await record_refund(_request(), 1, RefundCreate(amount=Decimal("9001"), method="manual"), db=db,
                            current_user=_user(1))
    with pytest.raises(BadRequestError):  # M-Pesa needs its code
        await record_refund(_request(), 1, RefundCreate(amount=Decimal("5000"), method="mpesa"), db=db,
                            current_user=_user(1))
    out = await record_refund(_request(), 1, RefundCreate(amount=Decimal("5000"), method="mpesa",
                              reference=" RFD123 ", reason="Booking dropped"), db=db, current_user=_user(1))
    assert (out.amount, out.reference, out.status, out.recorded_by_name) == (5000, "RFD123", "completed", "Mary Admin")
    assert (await _money(db, 1)).refund_owed == 4000
    assert await _owed(db) == {1: Decimal("4000")}
    # Cash needs no code; that settles it.
    await record_refund(_request(), 1, RefundCreate(amount=Decimal("4000"), method="manual"), db=db,
                        current_user=_user(1, "tenant_staff", owner=True))
    m = await _money(db, 1)
    assert (m.refunded, m.refund_owed, m.balance) == (9000, 0, 0)
    assert await _owed(db) == {}
    with pytest.raises(BadRequestError):  # nothing left to pay back
        await record_refund(_request(), 1, RefundCreate(amount=Decimal("1"), method="manual"), db=db,
                            current_user=_user(1))
    # The original payment was never touched.
    p = await db.get(Payment, 1)
    assert (p.amount, p.status) == (Decimal("9000"), PaymentStatus.completed)
    logs = (await db.execute(select(ActivityLog).where(ActivityLog.target_type == "refund"))).scalars().all()
    assert len(logs) == 2 and "paid back to Jane W" in logs[0].summary["headline"]


async def test_undo_a_refund(db):
    from app.core.errors import BadRequestError
    from app.routers.refunds import RefundCreate, RefundVoid, record_refund, void_refund

    out = await record_refund(_request(), 1, RefundCreate(amount=Decimal("9000"), method="manual"), db=db,
                              current_user=_user(1))
    assert (await _money(db, 1)).refund_owed == 0
    undone = await void_refund(_request(), out.id, RefundVoid(reason="Typed the wrong booking"), db=db,
                               current_user=_user(1))
    assert (undone.status, undone.void_reason) == ("void", "Typed the wrong booking")
    assert (await _money(db, 1)).refund_owed == 9000
    with pytest.raises(BadRequestError):
        await void_refund(_request(), out.id, RefundVoid(reason="again"), db=db, current_user=_user(1))


async def test_staff_and_other_agency_refused(db):
    from app.core.errors import AuthorizationError, NotFoundError
    from app.routers.refunds import RefundCreate, RefundVoid, list_refunds_owed, record_refund, void_refund

    with pytest.raises(AuthorizationError):
        await record_refund(_request(), 1, RefundCreate(amount=Decimal("10"), method="manual"), db=db,
                            current_user=_user(1, "tenant_staff"))
    with pytest.raises(NotFoundError):
        await record_refund(_request(), 1, RefundCreate(amount=Decimal("10"), method="manual"), db=db,
                            current_user=_user(2))
    out = await record_refund(_request(), 1, RefundCreate(amount=Decimal("10"), method="manual"), db=db,
                              current_user=_user(1))
    with pytest.raises(AuthorizationError):
        await void_refund(_request(), out.id, RefundVoid(reason="x"), db=db, current_user=_user(1, "tenant_staff"))
    with pytest.raises(NotFoundError):
        await void_refund(_request(), out.id, RefundVoid(reason="x"), db=db, current_user=_user(2))
    # Staff can see the to-do; another agency sees nothing.
    seen = await list_refunds_owed(_request(), db=db, current_user=_user(1, "tenant_staff"))
    assert [(r.booking_id, r.amount, r.client_name) for r in seen] == [(1, 8990, "Jane W")]
    assert await list_refunds_owed(_request(), db=db, current_user=_user(2)) == []


async def test_overview_shows_refunds_and_money(db):
    from app.routers.booking.overview import BookingOverviewOut, booking_overview
    from app.routers.refunds import RefundCreate, record_refund

    await record_refund(_request(), 1, RefundCreate(amount=Decimal("3000"), method="bank", reference="BK9"), db=db,
                        current_user=_user(1))
    db.expire_all()
    out = await booking_overview(_request(), 1, db=db, current_user=_user(1))
    BookingOverviewOut.model_validate(out)
    assert [(r.amount, r.method, r.reference) for r in out.refunds] == [(3000, "bank", "BK9")]
    assert (out.money.received, out.money.refunded, out.money.refund_owed, out.money.balance) == (9000, 3000, 6000, -6000)
    assert any(e.action == "refund_recorded" for e in out.history)


async def test_keep_instead_of_refund_and_undo(db):
    # The agency agrees with the client that some money stays: no money moves, it just stops being owed.
    from app.core.errors import AuthorizationError, BadRequestError
    from app.routers.booking.overview import booking_overview
    from app.routers.refunds import RefundKeep, RefundVoid, keep_instead_of_refund, void_refund

    with pytest.raises(AuthorizationError):
        await keep_instead_of_refund(_request(), 1, RefundKeep(amount=Decimal("10"), reason="x"), db=db,
                                     current_user=_user(1, "tenant_staff"))
    with pytest.raises(BadRequestError):  # more than is owed
        await keep_instead_of_refund(_request(), 1, RefundKeep(amount=Decimal("9001"), reason="x"), db=db,
                                     current_user=_user(1))
    with pytest.raises(BadRequestError):  # booking 2 owes nothing back
        await keep_instead_of_refund(_request(), 2, RefundKeep(amount=Decimal("1"), reason="x"), db=db,
                                     current_user=_user(1))
    with pytest.raises(ValueError):
        RefundKeep(amount=Decimal("5"), reason="   ")
    out = await keep_instead_of_refund(_request(), 1, RefundKeep(amount=Decimal("4000"), reason=" Agreed by phone "),
                                       db=db, current_user=_user(1))
    assert (out.kind, out.method, out.amount, out.reason) == ("kept", None, 4000, "Agreed by phone")
    m = await _money(db, 1)
    assert (m.refunded, m.kept_no_refund, m.refund_owed) == (0, 4000, 5000)
    assert await _owed(db) == {1: Decimal("5000")}
    db.expire_all()
    ov = await booking_overview(_request(), 1, db=db, current_user=_user(1))
    assert ov.money.kept_no_refund == 4000 and [r.kind for r in ov.refunds] == ["kept"]
    assert any(e.action == "refund_kept" for e in ov.history)
    await void_refund(_request(), out.id, RefundVoid(reason="Client asked again"), db=db, current_user=_user(1))
    assert (await _money(db, 1)).refund_owed == 9000
