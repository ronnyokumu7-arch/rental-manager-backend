"""Trips start and end only when staff say so, and a car can't be booked twice (2027-01-01).

Needs a THROWAWAY Postgres: see tests/_realdb.py.
"""
import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
from types import SimpleNamespace

import pytest
import pytest_asyncio
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker

from _realdb import fresh_database, requires_test_db

pytestmark = [pytest.mark.asyncio, requires_test_db]
H = lambda h: timedelta(hours=h)  # noqa: E731
STAFF = SimpleNamespace(id=100, tenant_id=1, full_name="Mary")


def now():
    return datetime.now(timezone.utc)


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
    import app.models.airport_transfer  # noqa: F401
    from app.jobs import booking_jobs
    from app.services import booking_factory, booking_lifecycle

    async def quiet(*_a, **_k):
        return None

    for name in ("invalidate_booking_cache", "invalidate_invoice_cache", "invalidate_vehicle_cache"):
        monkeypatch.setattr(booking_factory, name, quiet)
    for name in ("invalidate_booking_cache", "invalidate_vehicle_cache"):
        monkeypatch.setattr(booking_lifecycle, name, quiet)
    monkeypatch.setattr(booking_factory.BookingTaskService, "on_booking_created", quiet)

    tables = ["tenants", "users", "clients", "vehicles", "drivers", "bookings", "invoices", "payments", "refunds",
              "activity_logs", "contracts", "contract_versions", "contract_originals", "tenant_profiles",
              "partner_time_off", "tenant_policies", "notifications", "commission_events", "platform_settings",
              "partners", "partner_agreements", "partner_vehicle_assignments", "partner_trips",
              "partner_ledger_entries", "booking_charges"]
    async with fresh_database(tables, autoflush=False) as (session, engine):
        from app.models.clients import Client, ClientStatus
        from app.models.tenants import Tenant
        from app.models.users import User, UserRole
        from app.models.vehicles import Vehicle, VehicleStatus

        @asynccontextmanager
        async def same_session():
            yield session

        redis = FakeRedis()

        async def get_redis():
            return redis

        monkeypatch.setattr(booking_jobs, "AsyncSessionLocal", same_session)
        monkeypatch.setattr(booking_jobs, "get_redis", get_redis)
        session.add(Tenant(id=1, name="Agency 1", email="agency1@example.test"))
        await session.commit()
        session.add(User(id=100, tenant_id=1, full_name="Mary Admin", email="mary@example.test",
                         password_hash="x", role=UserRole.tenant_admin))
        for i in (1, 2):
            session.add(Client(id=i, tenant_id=1, status=ClientStatus.active, first_name="Jane", last_name=f"W{i}",
                               full_name=f"Jane W{i}", phone=f"+25470000000{i}", id_type="national_id", id_number=f"ID{i}"))
            session.add(Vehicle(id=i, tenant_id=1, make="Toyota", model="Axio", year=2018, plate_number=f"KAA 00{i}A",
                                daily_rate=D("5000"), current_mileage=1000, status=VehicleStatus.available))
        await session.commit()
        session.info["engine"] = engine
        yield session


async def _book(db, pickup, ret, *, car=1, client=1):
    from app.schemas.booking import BookingCreate
    from app.services import booking_factory

    made = await booking_factory.create_booking(
        db, BookingCreate(client_id=client, vehicle_id=car, pickup_at=pickup, scheduled_return_at=ret), STAFF)
    return made.id


async def _ready(db, booking_id, *, pickup=None, ret=None):
    """Confirmed, signed and part paid; optionally moved in time."""
    from app.models.bookings import Booking, BookingStatus
    from app.models.contracts import Contract, ContractStatus
    from app.models.invoices import Invoice

    b = await db.get(Booking, booking_id)
    b.status = BookingStatus.confirmed
    c = (await db.execute(select(Contract).where(Contract.booking_id == booking_id))).scalars().first()
    c.signed_by_client, c.status, c.handover_signed_at = True, ContractStatus.signed, now()
    inv = (await db.execute(select(Invoice).where(
        Invoice.booking_id == booking_id, Invoice.invoice_kind == "booking"))).scalars().first()
    inv.amount_paid = D("1000")
    await db.commit()
    await _move(db, booking_id, pickup, ret)


async def _move(db, booking_id, pickup=None, ret=None):
    from app.models.bookings import Booking

    b = await db.get(Booking, booking_id)
    if pickup:
        b.pickup_at = b.start_date = pickup
    if ret:
        b.scheduled_return_at = b.end_date = ret
    await db.commit()


async def _start(db, booking_id):
    from app.services.booking_lifecycle import BookingLifecycleService

    return await BookingLifecycleService.start_trip(db, booking_id, STAFF)


async def _state(db, booking_id):
    from app.models.bookings import Booking
    from app.models.vehicles import Vehicle

    db.expire_all()
    b = await db.get(Booking, booking_id)
    v = await db.get(Vehicle, b.vehicle_id)
    return b.status.value, v.status.value


async def _running(db, *, late_hours=None):
    """A started trip, back tomorrow, or late by that many hours."""
    bid = await _book(db, now() + H(1), now() + H(25))
    await _ready(db, bid)
    await _start(db, bid)
    if late_hours is not None:
        await _move(db, bid, now() - H(24 + late_hours), now() - H(late_hours))
    return bid


async def _notices(db):
    from app.models.notifications import Notification

    return [n.title for n in (await db.execute(select(Notification).order_by(Notification.id))).scalars().all()]


async def _partner(db):
    """Car 1 belongs to a partner with a running contract at 2,000 a day."""
    from app.partners.models import Partner, PartnerAgreement, PartnerAgreementStatus, PartnerVehicleAssignment

    db.add(Partner(id=1, tenant_id=1, full_name="Ann K", email="ann@example.test"))
    await db.commit()
    db.add(PartnerAgreement(id=1, tenant_id=1, partner_id=1, status=PartnerAgreementStatus.active,
                            starts_on=(now() - timedelta(days=60)).date()))
    await db.commit()
    db.add(PartnerVehicleAssignment(tenant_id=1, partner_id=1, vehicle_id=1, agreement_id=1, daily_rate=D("2000"),
                                    rate_type="daily"))
    await db.commit()


# ─── 1. Late cars ───────────────────────────────────────────────────────────
async def test_a_late_trip_keeps_running_and_staff_are_told_once(db):
    from app.jobs.booking_jobs import run_trip_reminders

    bid = await _running(db, late_hours=5)
    for _ in range(3):
        await run_trip_reminders()
    assert await _state(db, bid) == ("active", "rented")
    assert await _notices(db) == ["Car not back"]

    # Extended, then late again: that is a new reminder.
    await _move(db, bid, ret=now() - H(1))
    await run_trip_reminders()
    assert await _notices(db) == ["Car not back", "Car not back"]


async def test_a_late_trip_can_still_be_extended(db):
    from app.models.bookings import Booking
    from app.services import booking_factory

    bid = await _running(db, late_hours=5)
    b = await db.get(Booking, bid)
    done = await booking_factory.apply_change(db, b, user=STAFF, new_return_raw=b.scheduled_return_at + H(24))
    assert done["kind"] == "extend" and done["delta_amount"] == D("5000")


async def test_a_late_car_cannot_go_to_the_next_client(db):
    from app.core.errors import ConflictError
    from app.website.service import _busy_windows

    bid = await _book(db, now() + H(1), now() + H(2))
    nxt = await _book(db, now() + H(30), now() + H(54), client=2)
    await _ready(db, bid)
    await _start(db, bid)
    await _move(db, bid, now() - H(24), now() - H(1))
    with pytest.raises(ConflictError) as refused:
        await _book(db, now() + timedelta(minutes=1), now() + H(20), client=2)
    assert "Car Not Back Yet" in str(refused.value.detail)
    await db.rollback()
    assert (await _busy_windows(db, 1, [1], now(), now() + H(20)))[1], "the website must not offer it either"
    await _ready(db, nxt, pickup=now() - H(0.1))
    with pytest.raises(ConflictError) as refused:
        await _start(db, nxt)
    assert "Car Not Back Yet" in str(refused.value.detail)
    await db.rollback()
    assert await _state(db, nxt) == ("confirmed", "rented")


async def test_staff_say_when_a_late_car_came_back(db):
    from app.core.errors import ValidationFailedError
    from app.models.bookings import Booking
    from app.services.booking_lifecycle import BookingLifecycleService

    bid = await _running(db, late_hours=5)
    for wrong in (now() + H(1), now() - H(6)):
        with pytest.raises(ValidationFailedError):
            await BookingLifecycleService.complete(db, bid, STAFF, returned_at=wrong)
        await db.rollback()
    came_back = now() - H(3)
    await BookingLifecycleService.complete(db, bid, STAFF, returned_at=came_back)
    assert await _state(db, bid) == ("completed", "available")
    assert (await db.get(Booking, bid)).actual_return_at == came_back


async def test_late_days_wait_for_the_real_return_before_the_partner_is_paid(db):
    from app.partners.jobs import record_partner_earnings
    from app.partners.models import PartnerLedgerEntry, PartnerTrip
    from app.services.booking_lifecycle import BookingLifecycleService

    async def days():
        await record_partner_earnings(db, now())
        await db.commit()
        return (await db.execute(select(func.count(PartnerLedgerEntry.id)))).scalar_one()

    await _partner(db)
    bid = await _running(db)
    # Out for one day, due back 50 hours ago, and nobody has returned it in the app.
    out = now() - H(74)
    trip = (await db.execute(select(PartnerTrip))).scalars().one()
    trip.started_at, trip.scheduled_return_at = out, out + H(24)
    due = out + H(24)
    await db.commit()
    await _move(db, bid, out, due)
    assert await days() == 1
    # It really came back on time: still one day, not four.
    await BookingLifecycleService.complete(db, bid, STAFF, returned_at=due)
    assert await days() == 1


# ─── 2. No-shows ────────────────────────────────────────────────────────────
async def test_nothing_starts_by_itself_and_staff_are_told_once(db):
    from app.jobs.booking_jobs import run_trip_reminders
    from app.services.reconciliation import reconcile_tenant

    bid = await _book(db, now() + H(1), now() + H(25))
    await _ready(db, bid, pickup=now() - H(1))
    for _ in range(2):
        await reconcile_tenant(db, 1)
        await db.commit()
        await run_trip_reminders()
    assert await _state(db, bid) == ("confirmed", "available")
    assert await _notices(db) == ["Trip not started"]


async def test_old_bookings_that_never_started_send_nothing(db):
    from app.jobs.booking_jobs import run_trip_reminders

    bid = await _book(db, now() + H(1), now() + H(25))
    await _ready(db, bid, pickup=now() - H(200), ret=now() - H(150))
    await run_trip_reminders()
    assert await _notices(db) == []


async def test_undo_start_then_cancel_as_a_no_show(db):
    from app.models.bookings import Booking, CancellationReason
    from app.services.booking_lifecycle import BookingLifecycleService

    bid = await _running(db)
    await BookingLifecycleService.undo_start(db, bid, STAFF)
    assert await _state(db, bid) == ("confirmed", "available")
    assert (await db.get(Booking, bid)).pickup_mileage is None
    await BookingLifecycleService.cancel(db, bid, STAFF, CancellationReason.no_show, fee=D("1000"))
    assert (await _state(db, bid))[0] == "cancelled"


async def test_only_a_running_trip_can_be_undone(db):
    from app.core.errors import BadRequestError
    from app.services.booking_lifecycle import BookingLifecycleService

    bid = await _book(db, now() + H(1), now() + H(25))
    with pytest.raises(BadRequestError):
        await BookingLifecycleService.undo_start(db, bid, STAFF)


async def test_an_undone_start_earns_the_partner_nothing_and_can_start_again(db):
    from app.core.errors import ConflictError
    from app.partners.jobs import record_partner_earnings
    from app.partners.models import PartnerLedgerEntry, PartnerTrip
    from app.services.booking_lifecycle import BookingLifecycleService

    await _partner(db)
    bid = await _running(db)
    await BookingLifecycleService.undo_start(db, bid, STAFF)
    await record_partner_earnings(db, now() + H(48))
    assert (await db.execute(select(func.count(PartnerLedgerEntry.id)))).scalar_one() == 0
    await _start(db, bid)
    trips = (await db.execute(select(PartnerTrip.status, PartnerTrip.booking_id).order_by(PartnerTrip.id))).all()
    assert [(s.value, b) for s, b in trips] == [("cancelled", None), ("active", bid)]

    # Once a day has been recorded for the partner it is too late.
    trip = (await db.execute(select(PartnerTrip).where(PartnerTrip.booking_id == bid))).scalars().one()
    trip.started_at = now() - H(30)
    await db.commit()
    assert await record_partner_earnings(db, now()) == 1
    await db.commit()
    with pytest.raises(ConflictError):
        await BookingLifecycleService.undo_start(db, bid, STAFF)


async def test_commission_is_charged_once_across_an_undone_start(db):
    from app.models.commission import CommissionEvent
    from app.models.tenants import Tenant
    from app.services.booking_lifecycle import BookingLifecycleService

    tenant = await db.get(Tenant, 1)
    tenant.billing_cycle, tenant.trial_ends_at = "pay_as_you_go", None
    await db.commit()

    async def rows():
        db.expire_all()
        return [e.status.value for e in (await db.execute(select(CommissionEvent))).scalars().all()]

    bid = await _running(db)
    assert await rows() == ["unpaid"]
    await BookingLifecycleService.undo_start(db, bid, STAFF)
    assert await rows() == ["waived"]
    await _start(db, bid)
    assert await rows() == ["unpaid"]


# ─── 3. Booking a car that is out ───────────────────────────────────────────
async def test_a_car_on_a_trip_can_be_booked_for_later(db):
    from app.core.errors import ConflictError
    from app.models.vehicles import Vehicle, VehicleStatus

    bid = await _running(db)
    later = await _book(db, now() + H(240), now() + H(264), client=2)
    assert await _state(db, later) == ("pending", "rented") and await _state(db, bid) == ("active", "rented")
    with pytest.raises(ConflictError):          # but not for days it is out
        await _book(db, now() + H(20), now() + H(44), client=2)
    await db.rollback()
    car = await db.get(Vehicle, 2)
    car.status = VehicleStatus.maintenance
    await db.commit()
    with pytest.raises(ConflictError):          # a car in the garage still can't be booked
        await _book(db, now() + H(240), now() + H(264), car=2)


# ─── 4. Two people at once ──────────────────────────────────────────────────
async def _together(db, *jobs):
    """Each job in its own session, at the same moment. Returns results or errors."""
    from app.db.database import RlsAsyncSession

    make = async_sessionmaker(db.info["engine"], class_=RlsAsyncSession, expire_on_commit=False, autoflush=False)

    async def one(job, wait):
        await asyncio.sleep(wait)
        async with make() as own:
            return await job(own)

    return await asyncio.gather(*(one(job, wait) for job, wait in jobs), return_exceptions=True)


async def _overlaps(db):
    from sqlalchemy import text

    return (await db.execute(text(
        "select count(*) from bookings a join bookings b on a.vehicle_id = b.vehicle_id and a.id < b.id"
        " and a.pickup_at < b.scheduled_return_at and b.pickup_at < a.scheduled_return_at"
    ))).scalar_one()


async def test_two_new_bookings_for_the_same_days_only_one_is_saved(db):
    from app.core.errors import ConflictError

    for i in range(12):
        p = now() + H(100 + 48 * i)
        got = await _together(
            db, (lambda s: _book(s, p, p + H(24)), 0), (lambda s: _book(s, p, p + H(24), client=2), i * 0.003))
        refused = [g for g in got if isinstance(g, Exception)]
        assert len(refused) == 1 and isinstance(refused[0], ConflictError), got
    assert await _overlaps(db) == 0


async def test_extending_and_booking_the_same_days_only_one_is_saved(db):
    from app.core.errors import ConflictError
    from app.models.bookings import Booking
    from app.services import booking_factory

    for i in range(10):
        p = now() + H(100 + 240 * i)
        first = await _book(db, p, p + H(24))

        async def extend(s):
            return await booking_factory.apply_change(
                s, await s.get(Booking, first), user=STAFF, new_return_raw=p + H(72))

        got = await _together(db, (extend, 0), (lambda s: _book(s, p + H(30), p + H(54), client=2), i * 0.005))
        refused = [g for g in got if isinstance(g, Exception)]
        assert len(refused) == 1 and isinstance(refused[0], ConflictError), got
    assert await _overlaps(db) == 0


async def test_two_different_cars_at_once_both_save_with_their_own_numbers(db):
    from app.models.bookings import Booking

    for i in range(8):
        p = now() + H(100 + 48 * i)
        got = await _together(
            db, (lambda s: _book(s, p, p + H(24)), 0), (lambda s: _book(s, p, p + H(24), car=2, client=2), i * 0.003))
        assert not [g for g in got if isinstance(g, Exception)], got
    numbers = (await db.execute(select(Booking.booking_number))).scalars().all()
    assert len(numbers) == len(set(numbers)) == 16
