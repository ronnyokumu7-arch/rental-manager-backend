"""The nightly jobs on a real database: billing skips the free tenant, and bookings with
money still owed are not archived. Needs a THROWAWAY Postgres: see tests/_realdb.py."""
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
import pytest_asyncio
from sqlalchemy import select, update

from _realdb import fresh_database, requires_test_db

pytestmark = [pytest.mark.asyncio, requires_test_db]
NOW = datetime.now(timezone.utc)
LONG_AGO = NOW - timedelta(days=45)
FREE, OTHER = 1, 2


class FakeRedis:
    def __init__(self):
        self.held = {}

    async def set(self, key, value, **_k):
        self.held[key] = value
        return True

    async def get(self, key):
        return self.held.get(key)

    async def delete(self, key):
        self.held.pop(key, None)


@pytest_asyncio.fixture
async def db(monkeypatch):
    import app.models.airport_transfer  # noqa: F401  (Booking refers to it by name)
    from app.core.config import get_settings
    from app.jobs import booking_jobs, subscription_jobs

    monkeypatch.setattr(get_settings(), "free_tenant_id", FREE)
    tables = ["tenants", "users", "clients", "vehicles", "bookings", "invoices", "payments", "refunds", "subscriptions"]
    async with fresh_database(tables, autoflush=False) as (session, _engine):
        @asynccontextmanager
        async def same_session():
            yield session

        async def redis():
            return FakeRedis()

        async def quiet(*_a, **_k):
            return None

        for jobs in (booking_jobs, subscription_jobs):
            monkeypatch.setattr(jobs, "AsyncSessionLocal", same_session)
            monkeypatch.setattr(jobs, "get_redis", redis)
        monkeypatch.setattr(subscription_jobs, "invalidate_subscription_cache", quiet)

        from app.models.tenants import Tenant
        for tid in (FREE, OTHER):
            session.add(Tenant(id=tid, name=f"Agency {tid}", email=f"agency{tid}@example.test"))
        await session.commit()
        yield session


@pytest.fixture
def emails(monkeypatch):
    from app.jobs import subscription_jobs

    sent = []

    def record(kind):
        async def send(**k):
            sent.append((kind, k["company_name"]))
        return send

    for name in ("send_trial_ending_warning", "send_subscription_past_due", "send_subscription_suspended"):
        monkeypatch.setattr(subscription_jobs, name, record(name))
    return sent


async def _ended_subscriptions(db):
    from app.models.subscriptions import BillingCycle, PlanType, Subscription, SubscriptionStatus

    for tid in (FREE, OTHER):
        db.add(Subscription(tenant_id=tid, plan=PlanType.pro, billing_cycle=BillingCycle.monthly,
                            status=SubscriptionStatus.active, starts_at=NOW - timedelta(days=90),
                            ends_at=LONG_AGO, grace_period_ends_at=NOW + timedelta(days=3)))
    await db.commit()


async def _statuses(db):
    from app.models.subscriptions import Subscription

    rows = await db.execute(select(Subscription.tenant_id, Subscription.status))
    return {tid: status.value for tid, status in rows.all()}


async def test_an_ended_subscription_never_touches_the_free_tenant(db, emails, monkeypatch):
    from app.core import free_period
    from app.jobs.subscription_jobs import run_subscription_lifecycle

    monkeypatch.setattr(free_period, "billing_paused", lambda now=None: False)  # after the free period

    await _ended_subscriptions(db)
    await run_subscription_lifecycle()
    assert await _statuses(db) == {FREE: "active", OTHER: "past_due"}
    assert [(kind, name.lower()) for kind, name in emails] == [("send_subscription_past_due", "agency 2")]


async def test_billing_does_not_run_without_the_free_tenant_setting(db, emails, monkeypatch):
    from app.core.config import get_settings
    from app.jobs.subscription_jobs import run_subscription_lifecycle

    monkeypatch.setattr(get_settings(), "free_tenant_id", None)
    await _ended_subscriptions(db)
    await run_subscription_lifecycle()
    assert await _statuses(db) == {FREE: "active", OTHER: "active"}
    assert emails == []


async def test_archive_leaves_bookings_with_money_owed(db):
    from app.jobs.booking_jobs import run_booking_auto_archive
    from app.models.bookings import Booking, BookingStatus
    from app.models.clients import Client, ClientStatus
    from app.models.invoices import Invoice, InvoiceStatus
    from app.models.vehicles import Vehicle

    db.add(Client(id=1, tenant_id=1, status=ClientStatus.active, first_name="Jane", last_name="W",
                  full_name="Jane W", phone="+254700000001", id_type="national_id", id_number="ID1"))
    db.add(Vehicle(id=1, tenant_id=1, make="Toyota", model="Axio", year=2018, plate_number="KAA 001A"))
    await db.commit()
    for bid in (1, 2, 3, 4, 5):
        db.add(Booking(id=bid, booking_number=f"B{bid}", tenant_id=1, client_id=1, vehicle_id=1,
                       status=BookingStatus.completed, start_date=LONG_AGO - timedelta(days=3),
                       end_date=LONG_AGO, total_amount=Decimal("9000")))
    await db.commit()

    def bill(bid, status, paid, due="9000"):
        db.add(Invoice(tenant_id=1, booking_id=bid, invoice_number=f"INV-{bid}", status=status,
                       amount_due=Decimal(due), amount_paid=Decimal(paid), due_date=LONG_AGO))

    bill(1, InvoiceStatus.paid, "9000")            # settled
    bill(2, InvoiceStatus.partially_paid, "4000")  # the client owes 5,000
    bill(3, InvoiceStatus.void, "0")               # cancelled bill: nothing owed
    bill(4, InvoiceStatus.paid, "9000", "6000")    # 3,000 to give back to the client
    bill(5, InvoiceStatus.paid, "9000")            # settled, but recent
    await db.commit()
    await db.execute(update(Booking).where(Booking.id != 5).values(updated_at=LONG_AGO))
    await db.commit()

    await run_booking_auto_archive()
    archived = (await db.execute(select(Booking.id).where(Booking.is_archived.is_(True)))).scalars().all()
    assert sorted(archived) == [1, 3]
