"""Unfinished bookings and money (user decisions 2027-01-01):
- an unconfirmed booking holds its car only until its pickup time, then the car is free;
  confirming it later checks the car is still free;
- at its original end date it cancels itself as expired: no fee, money shows as owed back;
- a cancel waits while a payment the client reported is still being checked;
- the public date change is for self-drive only.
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


def _user():
    from app.models.users import UserRole

    return SimpleNamespace(id=100, role=UserRole.tenant_admin, tenant_id=1, is_tenant_owner=True,
                           full_name="Mary Admin")


@pytest_asyncio.fixture
async def db(monkeypatch):
    import app.models.airport_transfer  # noqa: F401  (Booking refers to it by name)
    from app.services import booking_lifecycle

    async def no_cache(*_a, **_kw):
        return None

    monkeypatch.setattr(booking_lifecycle, "invalidate_booking_cache", no_cache)
    monkeypatch.setattr(booking_lifecycle, "invalidate_vehicle_cache", no_cache)

    tables = ["tenants", "users", "clients", "vehicles", "drivers", "bookings", "invoices", "payments", "refunds",
              "activity_logs", "contracts", "tenant_profiles", "partner_time_off", "tenant_policies"]
    async with fresh_database(tables, autoflush=False) as (session, _engine):
        from sqlalchemy import text
        from app.models.bookings import Booking, BookingStatus
        from app.models.clients import Client, ClientStatus
        from app.models.invoices import Invoice, InvoiceStatus
        from app.models.tenants import Tenant
        from app.models.users import User, UserRole
        from app.models.vehicles import Vehicle

        session.add(Tenant(id=1, name="Agency 1", email="agency1@example.test"))
        await session.commit()
        session.add(User(id=100, tenant_id=1, full_name="Mary Admin", email="mary@example.test",
                         password_hash="x", role=UserRole.tenant_admin))
        session.add(Client(id=1, tenant_id=1, status=ClientStatus.active, first_name="Jane", last_name="W",
                           full_name="Jane W", phone="+254700000001", id_type="national_id", id_number="ID1"))
        session.add(Vehicle(id=1, tenant_id=1, make="Toyota", model="Axio", year=2018, plate_number="KAA 001A",
                            daily_rate=Decimal("3000")))
        await session.commit()

        def booking(bid, hours_to_pickup, days=3, status=BookingStatus.pending, service="selfdrive"):
            start = NOW + timedelta(hours=hours_to_pickup)
            end = start + timedelta(days=days)
            return Booking(id=bid, booking_number=f"B{bid}", tenant_id=1, client_id=1, vehicle_id=1, status=status,
                           service_type=service, start_date=start, pickup_at=start, end_date=end,
                           scheduled_return_at=end, daily_rate=Decimal("3000"), billable_days=days,
                           total_amount=Decimal(3000 * days), computed_total=Decimal(3000 * days))

        # 1: unconfirmed, pickup 5 hours ago, ends in 2 days (car is free for others now).
        # 2: unconfirmed, pickup in 2 days (still holds the car).
        # 3: unconfirmed, pickup 4 days ago, ended a day ago, part paid (expires by itself).
        session.add_all([booking(1, -5, days=2), booking(2, 48), booking(3, -96)])
        await session.commit()
        session.add_all([
            Invoice(id=1, tenant_id=1, booking_id=1, invoice_number="INV1", status=InvoiceStatus.sent,
                    amount_due=Decimal("9000"), amount_paid=Decimal("0"), due_date=NOW, share_token="tok-1"),
            Invoice(id=3, tenant_id=1, booking_id=3, invoice_number="INV3", status=InvoiceStatus.partially_paid,
                    amount_due=Decimal("9000"), amount_paid=Decimal("4000"), due_date=NOW, share_token="tok-3"),
        ])
        await session.commit()
        for table in ("bookings", "invoices", "payments"):
            await session.execute(text(f"SELECT setval('{table}_id_seq', 100)"))
        await session.commit()
        yield session


async def _get(db, model, pk):
    db.expire_all()
    return await db.get(model, pk)


async def _free(db, start, end, exclude=None):
    from app.services.booking_factory import _assert_vehicle_free

    await _assert_vehicle_free(db, tenant_id=1, vehicle_id=1, pickup=start, ret=end, plate="KAA 001A",
                               exclude_booking_id=exclude)


async def _report(db, invoice_id, amount, ref="QAB12CD34E"):
    from app.models.payments import Payment, PaymentMethod, PaymentStatus

    db.add(Payment(invoice_id=invoice_id, tenant_id=1, amount=Decimal(amount), method=PaymentMethod.mpesa,
                   reference=ref, status=PaymentStatus.pending))
    await db.commit()


async def test_unconfirmed_holds_the_car_only_until_pickup(db):
    from app.core.errors import ConflictError

    # Booking 1's pickup passed unconfirmed: its days are free for a new booking.
    await _free(db, NOW + timedelta(hours=1), NOW + timedelta(days=1))
    await db.rollback()
    # Booking 2 is still before its pickup: it holds the car.
    with pytest.raises(ConflictError):
        await _free(db, NOW + timedelta(days=2, hours=2), NOW + timedelta(days=3))
    await db.rollback()


async def test_website_search_follows_the_same_rule(db):
    from app.website.service import _busy_windows

    busy = await _busy_windows(db, 1, [1], NOW - timedelta(days=10), NOW + timedelta(days=10))
    windows = busy[1]
    assert len(windows) == 1                          # only booking 2; 1 and 3 passed pickup unconfirmed
    assert windows[0][0] > NOW + timedelta(days=1)


async def test_confirm_checks_the_car_is_still_free(db):
    from app.core.errors import ConflictError
    from app.models.bookings import Booking, BookingStatus
    from app.services.booking_lifecycle import BookingLifecycleService

    # Nobody took the car: booking 1 confirms fine even after its pickup passed.
    out = await BookingLifecycleService.confirm(db, 1, _user())
    assert out.status == BookingStatus.confirmed

    # Booking 3's dates: someone else now holds the car for part of them.
    b3 = await _get(db, Booking, 3)
    db.add(Booking(id=50, booking_number="B50", tenant_id=1, client_id=1, vehicle_id=1,
                   status=BookingStatus.confirmed, service_type="selfdrive",
                   start_date=b3.pickup_at + timedelta(hours=2), pickup_at=b3.pickup_at + timedelta(hours=2),
                   end_date=b3.pickup_at + timedelta(days=1), scheduled_return_at=b3.pickup_at + timedelta(days=1),
                   daily_rate=Decimal("3000"), billable_days=1, total_amount=Decimal("3000")))
    await db.commit()
    with pytest.raises(ConflictError) as e:
        await BookingLifecycleService.confirm(db, 3, _user())
    assert e.value.response.title == "Car Taken Meanwhile"
    await db.rollback()
    assert (await _get(db, Booking, 3)).status == BookingStatus.pending


async def test_client_confirm_says_contact_the_agency(db):
    from app.core.errors import BadRequestError
    from app.models.bookings import Booking, BookingStatus
    from app.services.booking_lifecycle import BookingLifecycleService

    b1 = await _get(db, Booking, 1)
    db.add(Booking(id=51, booking_number="B51", tenant_id=1, client_id=1, vehicle_id=1,
                   status=BookingStatus.confirmed, service_type="selfdrive",
                   start_date=NOW + timedelta(hours=1), pickup_at=NOW + timedelta(hours=1),
                   end_date=NOW + timedelta(days=1), scheduled_return_at=NOW + timedelta(days=1),
                   daily_rate=Decimal("3000"), billable_days=1, total_amount=Decimal("3000")))
    await db.commit()
    b1 = await _get(db, Booking, 1)
    with pytest.raises(BadRequestError) as e:
        await BookingLifecycleService.confirm_client(db, b1)
    assert e.value.response.title == "Contact the Agency"
    await db.rollback()


async def test_cancel_waits_for_a_reported_payment(db):
    from app.core.errors import BadRequestError, ConflictError
    from app.models.bookings import Booking, BookingStatus, CancellationReason
    from app.models.payments import Payment, PaymentStatus
    from app.routers.booking.cancellation import cancel_preview
    from app.services.booking_lifecycle import BookingLifecycleService
    from sqlalchemy import select

    await _report(db, 1, "2500")
    preview = await cancel_preview(request=_request(), booking_id=1,
                                   db=db, current_user=_user())
    assert (preview.waiting_reports, preview.waiting_amount) == (1, 2500)

    with pytest.raises(ConflictError) as e:
        await BookingLifecycleService.cancel(db, 1, _user(), CancellationReason.client_cancelled)
    assert e.value.response.title == "Check the Payment First"
    assert "KES 2,500 (QAB12CD34E)" in e.value.response.message
    await db.rollback()

    with pytest.raises(BadRequestError) as e:
        await BookingLifecycleService.cancel_client(db, await _get(db, Booking, 1), CancellationReason.client_cancelled)
    assert e.value.response.title == "Payment Still Being Checked"
    await db.rollback()
    assert (await _get(db, Booking, 1)).status == BookingStatus.pending

    # Once it is checked (rejected here), the cancel goes through.
    pay = (await db.execute(select(Payment).where(Payment.invoice_id == 1))).scalars().one()
    pay.status = PaymentStatus.failed
    await db.commit()
    out = await BookingLifecycleService.cancel(db, 1, _user(), CancellationReason.agency_cancelled)
    assert out.status == BookingStatus.cancelled


async def test_expiry_cancels_after_the_end_date_with_money_owed_back(db):
    from app.jobs.booking_jobs import expire_unconfirmed
    from app.models.bookings import Booking, BookingStatus
    from app.models.invoices import Invoice, InvoiceStatus
    from app.services.booking_money import booking_money

    done, tenants = await expire_unconfirmed(db)
    assert (done, tenants) == (1, {1})                # only booking 3 has ended
    b3 = await _get(db, Booking, 3)
    assert (b3.status, b3.cancellation_reason, b3.cancelled_by) == (BookingStatus.cancelled, "expired_unpaid", None)
    assert (await _get(db, Invoice, 3)).status == InvoiceStatus.void
    m = await booking_money(db, await _get(db, Booking, 3))
    assert (m.charged, m.received, m.refund_owed, m.client_owes) == (0, 4000, 4000, 0)
    for bid in (1, 2):
        assert (await _get(db, Booking, bid)).status == BookingStatus.pending

    # Run again: nothing more to do.
    assert (await expire_unconfirmed(db))[0] == 0


async def test_expiry_waits_for_a_reported_payment(db):
    from app.jobs.booking_jobs import expire_unconfirmed
    from app.models.bookings import Booking, BookingStatus

    await _report(db, 3, "5000")
    assert (await expire_unconfirmed(db))[0] == 0
    assert (await _get(db, Booking, 3)).status == BookingStatus.pending


async def test_public_date_change_is_for_self_drive_only(db):
    from app.core.errors import BadRequestError
    from app.models.bookings import Booking
    from app.routers.invoice.public import ReschedulePayload, reschedule_booking_public

    b2 = await _get(db, Booking, 2)
    b2.service_type = "pro_driver"
    await db.commit()
    from app.models.invoices import Invoice, InvoiceStatus

    db.add(Invoice(id=2, tenant_id=1, booking_id=2, invoice_number="INV2", status=InvoiceStatus.sent,
                   amount_due=Decimal("9000"), amount_paid=Decimal("0"), due_date=NOW, share_token="tok-2"))
    await db.commit()
    payload = ReschedulePayload(pickup_at=NOW + timedelta(days=5), scheduled_return_at=NOW + timedelta(days=7))
    with pytest.raises(BadRequestError) as e:
        await reschedule_booking_public(request=_request(), token="tok-2", payload=payload, db=db)
    assert e.value.response.title == "Contact the Agency"
    assert "change the dates of this booking" in e.value.response.message


async def test_clients_owing_lists_what_each_client_owes(db):
    from app.routers.client.summary import clients_owing

    rows = await clients_owing(request=_request(), db=db, current_user=_user(), scope=SimpleNamespace(tenant_id=1))
    assert [(r.client_id, r.owed, r.overdue) for r in rows] == [(1, 14000, 14000)]   # 9,000 + 5,000 left, both due
    other = await clients_owing(request=_request(), db=db, current_user=_user(), scope=SimpleNamespace(tenant_id=2))
    assert other == []


async def test_waiting_to_be_paid_leaves_out_quotations(db):
    from app.models.invoices import Invoice, InvoiceStatus
    from app.services.earnings import waiting_to_be_paid

    db.add(Invoice(id=9, tenant_id=1, booking_id=2, invoice_number="Q2", doc_type="quotation",
                   status=InvoiceStatus.sent, amount_due=Decimal("9000"), amount_paid=Decimal("0"), due_date=NOW))
    await db.commit()
    assert await waiting_to_be_paid(db, 1) == Decimal("14000")        # 9,000 + 5,000 left; not the quotation
