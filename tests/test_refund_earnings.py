"""Earnings and refunds (user decision 2027-01-01): money paid back comes off what
was earned, on the day it went back, except deposit money going home (deposits were
never earned); deposit money the agency keeps counts. Each refund row records its
deposit part when it is made: paid back from the deposit first, kept from the
booking first.
Needs a THROWAWAY Postgres: see tests/_realdb.py.
"""
import random
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace

import pytest
import pytest_asyncio
from fastapi import Request

from _realdb import fresh_database, requires_test_db

NOW = datetime.now(timezone.utc)


def _request() -> Request:
    return Request({"type": "http", "method": "POST", "path": "/", "headers": [], "client": ("127.0.0.1", 1)})


def _admin():
    from app.models.users import UserRole

    return SimpleNamespace(id=100, role=UserRole.tenant_admin, tenant_id=1, is_tenant_owner=False, full_name="Mary Admin")


@pytest_asyncio.fixture
async def db():
    import app.models.airport_transfer  # noqa: F401  (Booking refers to it by name)

    tables = ["tenants", "users", "clients", "vehicles", "bookings", "invoices", "payments", "refunds", "booking_charges",
              "activity_logs", "contracts", "receipt_originals", "tenant_profiles", "mpesa_configs", "drivers"]
    async with fresh_database(tables, autoflush=False) as (session, _engine):
        from app.models.bookings import Booking, BookingStatus
        from app.models.clients import Client, ClientStatus
        from app.models.invoices import Invoice, InvoiceStatus
        from app.models.payments import Payment, PaymentMethod, PaymentStatus
        from app.models.tenants import Tenant
        from app.models.users import User, UserRole
        from app.models.vehicles import Vehicle

        session.add(Tenant(id=1, name="Agency 1", email="agency1@example.test"))
        await session.commit()
        session.add(User(id=100, tenant_id=1, full_name="Mary Admin", email="mary@example.test",
                         password_hash="x", role=UserRole.tenant_admin))
        session.add(Client(id=1, tenant_id=1, status=ClientStatus.active, first_name="Jane", last_name="W",
                           full_name="Jane W", phone="+254700000001", id_type="national_id", id_number="ID1"))
        session.add(Vehicle(id=1, tenant_id=1, make="Toyota", model="Axio", year=2018, plate_number="KAA 001A"))
        await session.commit()
        # Rent 10000 paid in full; deposit 5000 paid; car checked in with 1000 of the deposit used
        # (the deposit invoice then asks for 1000), so 4000 of the deposit is owed back.
        session.add(Booking(id=1, booking_number="B1", tenant_id=1, client_id=1, vehicle_id=1,
                            status=BookingStatus.completed, start_date=NOW - timedelta(days=5),
                            end_date=NOW - timedelta(days=1), total_amount=Decimal("10000"),
                            deposit_amount=Decimal("5000"), checked_in_at=NOW - timedelta(days=1)))
        await session.commit()
        session.add(Invoice(id=1, tenant_id=1, booking_id=1, invoice_number="INV1", status=InvoiceStatus.paid,
                            amount_due=Decimal("10000"), amount_paid=Decimal("10000"), due_date=NOW))
        session.add(Invoice(id=2, tenant_id=1, booking_id=1, invoice_number="DEP1", status=InvoiceStatus.paid,
                            invoice_kind="deposit", amount_due=Decimal("1000"), amount_paid=Decimal("5000"),
                            due_date=NOW))
        await session.commit()
        for pid, inv, amount in ((1, 1, "10000"), (2, 2, "5000")):
            session.add(Payment(id=pid, invoice_id=inv, tenant_id=1, amount=Decimal(amount),
                                method=PaymentMethod.mpesa, reference=f"P{pid}", status=PaymentStatus.completed,
                                paid_at=NOW - timedelta(days=4)))
        await session.commit()
        yield session


async def _earned(db):
    from app.services.earnings import earned_between

    db.expire_all()
    return await earned_between(db, 1)


async def _refund(db, amount, method="manual"):
    from app.routers.refunds import RefundCreate, record_refund

    return await record_refund(_request(), 1, RefundCreate(amount=Decimal(amount), method=method), db=db,
                               current_user=_admin())


async def _keep(db, amount, reason="Agreed with the client"):
    from app.routers.refunds import RefundKeep, keep_instead_of_refund

    return await keep_instead_of_refund(_request(), 1, RefundKeep(amount=Decimal(amount), reason=reason), db=db,
                                        current_user=_admin())


async def _parts(db):
    from sqlalchemy import select

    from app.models.refunds import Refund

    db.expire_all()
    return [(r.amount, r.deposit_part) for r in (await db.execute(select(Refund).order_by(Refund.id))).scalars()]


@pytest.mark.asyncio
@requires_test_db
async def test_deposit_going_home_leaves_earnings_alone(db):
    assert await _earned(db) == 11000            # rent + the 1000 of deposit used
    await _refund(db, "4000")
    assert await _parts(db) == [(Decimal("4000"), Decimal("4000"))]
    assert await _earned(db) == 11000


@pytest.mark.asyncio
@requires_test_db
async def test_booking_money_paid_back_comes_off(db):
    from app.models.invoices import Invoice

    # A 2000 discount: the client overpaid 2000 on the booking, on top of the 4000 deposit owed back.
    (await db.get(Invoice, 1)).amount_due = Decimal("8000")
    await db.commit()
    await _refund(db, "5000")                    # the deposit's 4000 first, then 1000 of the booking
    assert await _parts(db) == [(Decimal("5000"), Decimal("4000"))]
    assert await _earned(db) == 10000
    await _keep(db, "1000")                      # the rest of the overpaid rent kept: already counted
    assert await _parts(db) == [(Decimal("5000"), Decimal("4000")), (Decimal("1000"), Decimal("0"))]
    assert await _earned(db) == 10000


@pytest.mark.asyncio
@requires_test_db
async def test_deposit_money_kept_counts(db):
    await _keep(db, "4000", "Scratch on the door, agreed")
    assert await _parts(db) == [(Decimal("4000"), Decimal("4000"))]
    assert await _earned(db) == 15000


@pytest.mark.asyncio
@requires_test_db
async def test_undoing_a_refund_puts_earnings_back(db):
    from app.models.invoices import Invoice
    from app.routers.refunds import RefundVoid, void_refund

    (await db.get(Invoice, 1)).amount_due = Decimal("8000")
    await db.commit()
    out = await _refund(db, "6000")
    assert await _earned(db) == 9000             # 11000 less the 2000 of rent paid back
    await void_refund(_request(), out.id, RefundVoid(reason="Recorded twice"), db=db, current_user=_admin())
    assert await _earned(db) == 11000


@pytest.mark.asyncio
@requires_test_db
async def test_refunds_count_in_their_own_window(db):
    from app.models.invoices import Invoice
    from app.services.earnings import earned_between

    (await db.get(Invoice, 1)).amount_due = Decimal("8000")
    await db.commit()
    await _refund(db, "6000")
    db.expire_all()
    # Before today the refund hadn't happened; from today it takes its 2000 off.
    assert await earned_between(db, 1, None, NOW - timedelta(hours=1)) == 11000
    assert await earned_between(db, 1, NOW - timedelta(hours=1), None) == -2000


@pytest.mark.asyncio
@requires_test_db
async def test_financials_overview_takes_refunds_off(db):
    from app.models.invoices import Invoice
    from app.routers.financials import get_financial_overview

    (await db.get(Invoice, 1)).amount_due = Decimal("8000")
    await db.commit()
    await _refund(db, "6000")
    db.expire_all()
    out = await get_financial_overview(_request(), db=db, current_user=_admin())
    assert out.revenue_overview.total_revenue == 9000
    assert sum(m.amount for m in out.revenue_overview.monthly_trend) == 9000


def test_migration_split_matches_the_app():
    """The migration keeps its own copy of the rule; the two must agree."""
    import importlib.util
    import pathlib

    from app.models.refunds import RefundKind
    from app.services.refund_decisions import split_deposit_part

    path = next(pathlib.Path("alembic/versions").glob("b6d8f0a2c4e7_*.py"))
    spec = importlib.util.spec_from_file_location("mig", path)
    mig = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mig)
    rnd = random.Random(7)
    for _ in range(2000):
        v = [Decimal(rnd.randint(0, 20)) * 500 for _ in range(7)]
        kind = rnd.choice(["paid", "kept"])
        money = SimpleNamespace(booking_charged=v[0], booking_received=v[1], deposit_asked=v[2], deposit_received=v[3])
        settled_deposit = min(v[4], v[5])
        args = (v[5], settled_deposit, v[6] + 1)
        assert split_deposit_part(money, *args, RefundKind(kind)) == mig.split(*v[:4], *args, kind)


@pytest.mark.asyncio
@requires_test_db
async def test_payments_list_gets_money_paid_back_not_decisions(db):
    from app.routers.refunds import list_refunds

    await _refund(db, "1500")
    await _keep(db, "500")
    rows = await list_refunds(_request(), db=db, current_user=_admin())
    assert [(r.amount, r.kind, r.booking_number, r.client_name, r.recorded_by_name) for r in rows] == [
        (1500, "paid", "B1", "Jane W", "Mary Admin")
    ]
    other = SimpleNamespace(**{**vars(_admin()), "tenant_id": 2})
    assert await list_refunds(_request(), db=db, current_user=other) == []


async def _give_back(db, amount, reason="Car was late", method="mpesa", reference="RGB123"):
    from app.routers.refunds import RefundGiveBack, give_back

    return await give_back(_request(), 1, RefundGiveBack(amount=Decimal(amount), method=method,
                           reference=reference, reason=reason), db=db, current_user=_admin())


@pytest.mark.asyncio
@requires_test_db
async def test_give_money_back_on_a_settled_booking(db):
    from app.core.errors import BadRequestError
    from app.models.bookings import Booking
    from app.models.invoices import Invoice, InvoiceStatus
    from app.services.booking_money import booking_money

    with pytest.raises(BadRequestError):     # the deposit's 4000 is owed back: record that first
        await _give_back(db, "1500")
    await _refund(db, "4000")
    with pytest.raises(BadRequestError):     # never more than was paid on the invoice
        await _give_back(db, "10001")
    with pytest.raises(BadRequestError):     # M-Pesa needs its code
        await _give_back(db, "1500", reference=None)
    out = await _give_back(db, "1500")
    assert (out.amount, out.reason, out.reference) == (1500, "Car was late", "RGB123")
    db.expire_all()
    inv = await db.get(Invoice, 1)
    assert (inv.amount_due, inv.discount_amount, inv.discount_reason, inv.status) == (
        Decimal("8500"), Decimal("1500"), "Car was late", InvoiceStatus.paid)
    m = await booking_money(db, await db.get(Booking, 1))
    assert (m.refund_owed, m.client_owes, m.refunded) == (0, 0, 5500)
    assert await _parts(db) == [(Decimal("4000"), Decimal("4000")), (Decimal("1500"), Decimal("0"))]
    assert await _earned(db) == 9500         # 11000 less the 1500 given back


@pytest.mark.asyncio
@requires_test_db
async def test_give_back_refused_while_the_client_owes_or_cancelled(db):
    from app.core.errors import BadRequestError
    from app.models.bookings import Booking, BookingStatus
    from app.models.invoices import Invoice

    await _refund(db, "4000")
    (await db.get(Invoice, 1)).amount_paid = Decimal("9000")   # 1000 still owed on the rent
    await db.commit()
    with pytest.raises(BadRequestError, match="lower the price"):
        await _give_back(db, "500")
    (await db.get(Booking, 1)).status = BookingStatus.cancelled
    await db.commit()
    with pytest.raises(BadRequestError):
        await _give_back(db, "500")


def test_refunds_go_on_the_invoice_they_paid_back():
    """Deposit money on the deposit invoice, the rest on overpaid booking invoices, oldest first."""
    from app.services.invoice_refunds import place

    inv = lambda i, kind, due, paid: SimpleNamespace(id=i, invoice_kind=kind, amount_due=Decimal(due), amount_paid=Decimal(paid))
    ref = lambda amount, dep, ref: SimpleNamespace(amount=Decimal(amount), deposit_part=Decimal(dep), paid_at=NOW,
                                                  method="mpesa", reference=ref, reason=None)
    invoices = [inv(1, "booking", "8000", "10000"), inv(2, "deposit", "1000", "5000"), inv(3, "extension", "0", "500")]
    refunds = [ref("5000", "4000", "A"), ref("1500", "0", "B")]
    assert [(b.amount, b.reference) for b in place(invoices, refunds, 1)] == [(1000, "A"), (1000, "B")]
    assert [(b.amount, b.reference) for b in place(invoices, refunds, 2)] == [(4000, "A")]
    assert [(b.amount, b.reference) for b in place(invoices, refunds, 3)] == [(500, "B")]
    assert place(invoices, refunds, 9) == []


@pytest.mark.asyncio
@requires_test_db
async def test_invoice_shows_money_paid_back(db):
    from app.models.invoices import Invoice
    from app.services.invoice_pdf import _context

    await _refund(db, "4000")
    await _give_back(db, "1500")
    db.expire_all()
    rent = await _context(await db.get(Invoice, 1), db)
    assert (rent["state"], rent["total"], rent["paid"], rent["balance"]) == ("paid", "8,500.00", "8,500.00", "0.00")
    assert [(b["method"], b["reference"], b["amount"], b["reason"]) for b in rent["paid_back"]] == [
        ("M-Pesa", "RGB123", "1,500.00", "Car was late")
    ]
    deposit = await _context(await db.get(Invoice, 2), db)
    assert (deposit["paid"], [b["amount"] for b in deposit["paid_back"]]) == ("1,000.00", ["4,000.00"])


def test_payments_carry_the_booking_number():
    """Lists show the booking's own number, from the database or from the cache."""
    from app.schemas.payment import PaymentOut

    base = dict(id=1, invoice_id=1, tenant_id=1, amount=Decimal("10"), currency_code="KES", method="mpesa",
                status="completed", created_at=NOW)
    cached = PaymentOut(**base, invoice={"booking_id": 7, "booking": {"booking_number": "B202701007"}})
    loaded = PaymentOut(**base, invoice=SimpleNamespace(booking_id=7, invoice_number="INV-1",
                                                        booking=SimpleNamespace(booking_number="B202701007", client=None)))
    assert cached.model_dump()["booking_number"] == loaded.model_dump()["booking_number"] == "B202701007"
    assert PaymentOut(**base).model_dump()["booking_number"] is None
