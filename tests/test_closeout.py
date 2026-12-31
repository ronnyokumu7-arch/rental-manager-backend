"""Phase 7: close-out. Deposits, mileage readings, check-in and extra charges.

- A car's deposit is copied onto new bookings and billed on its own invoice,
  made together with the booking invoice. Staff can change it before check-in
  (never below what's paid). Cancelling and date changes never touch it as rent.
- Start trip takes the pickup reading (never below the car's last reading).
- Check-in takes the return reading (never below pickup), the extra charges,
  and settles the deposit: it covers the charges, the rest is owed back;
  charges above it go on an "extras" invoice. A running trip is returned and
  checked in in one step. Charges can be added/removed after check-in.
- Held deposit money isn't income in the money reports.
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
NOW = datetime.now(timezone.utc).replace(microsecond=0)
FUTURE = NOW + timedelta(days=10)


def _request() -> Request:
    # Own address: the limiter's in-memory allowance is per address.
    return Request({"type": "http", "method": "POST", "path": "/", "headers": [], "client": ("10.66.0.7", 1)})


def _user(role: str = "tenant_admin", owner: bool = False):
    from app.models.users import UserRole

    return SimpleNamespace(id=100, role=UserRole(role), tenant_id=1, is_tenant_owner=owner, full_name="Mary Admin")


@pytest_asyncio.fixture
async def db():
    import app.models.airport_transfer  # noqa: F401  (Booking refers to it by name)

    tables = ["tenants", "users", "clients", "vehicles", "bookings", "invoices", "payments", "refunds",
              "activity_logs", "contracts", "contract_versions", "receipt_originals", "tenant_profiles", "partner_time_off",
              "booking_charges", "partners", "partner_vehicle_assignments", "partner_trips",
              "mpesa_configs", "bank_account_configs", "airtel_money_configs"]
    async with fresh_database(tables, autoflush=False) as (session, _engine):
        from sqlalchemy import text
        from app.models.bookings import Booking, BookingStatus
        from app.models.clients import Client, ClientStatus
        from app.models.invoices import Invoice, InvoiceStatus
        from app.models.tenants import Tenant
        from app.models.users import User, UserRole
        from app.models.vehicles import Vehicle, VehicleStatus

        session.add(Tenant(id=1, name="Agency 1", email="agency1@example.test"))
        await session.commit()
        session.add(User(id=100, tenant_id=1, full_name="Mary Admin", email="mary@example.test",
                         password_hash="x", role=UserRole.tenant_admin))
        session.add(Client(id=1, tenant_id=1, status=ClientStatus.active, first_name="Jane", last_name="W",
                           full_name="Jane W", phone="+254700000001", id_type="national_id", id_number="ID1"))

        def car(vid, plate, status=VehicleStatus.available, km=0, deposit=0, due=False):
            return Vehicle(id=vid, tenant_id=1, make="Toyota", model="Axio", year=2018, plate_number=plate,
                           status=status, current_mileage=km, deposit_amount=Decimal(deposit), mileage_due=due)

        session.add_all([
            car(1, "KAA 001A", VehicleStatus.rented, km=40000, deposit=5000),
            car(2, "KAB 002B", km=20000, deposit=5000),
            car(3, "KAC 003C", km=10000, deposit=5000, due=True),
            car(4, "KAD 004D", deposit=3000),
            car(5, "KAE 005E", VehicleStatus.rented, km=7000),
        ])
        await session.commit()

        def booking(bid, vehicle, status, pickup, ret, deposit=5000, **kw):
            return Booking(id=bid, booking_number=f"B{bid}", tenant_id=1, client_id=1, vehicle_id=vehicle,
                           status=status, service_type="selfdrive", start_date=pickup, pickup_at=pickup,
                           end_date=ret, scheduled_return_at=ret, daily_rate=Decimal("3000"), billable_days=4,
                           computed_total=Decimal("12000"), total_amount=Decimal("12000"),
                           deposit_amount=Decimal(deposit), **kw)

        session.add_all([
            # 1: on a trip that's due back now (car 1 went out at 40,000 km)
            booking(1, 1, BookingStatus.active, NOW - timedelta(days=4), NOW - timedelta(hours=1), pickup_mileage=40000),
            # 2: confirmed, future; 4,000 of the rent paid, deposit not paid
            booking(2, 2, BookingStatus.confirmed, FUTURE, FUTURE + timedelta(days=4)),
            # 3: ended automatically, not checked in yet (went out at 10,000 km)
            booking(3, 3, BookingStatus.completed, NOW - timedelta(days=5), NOW - timedelta(days=1),
                    pickup_mileage=10000, actual_return_at=NOW - timedelta(hours=20)),
            # 5: on a trip due back in 2 days (no deposit)
            booking(5, 5, BookingStatus.active, NOW - timedelta(days=2), NOW + timedelta(days=2), deposit=0,
                    pickup_mileage=7000),
        ])
        await session.commit()

        def inv(iid, bid, kind, due, paid):
            due, paid = Decimal(due), Decimal(paid)
            status = InvoiceStatus.paid if paid >= due else InvoiceStatus.partially_paid if paid else InvoiceStatus.sent
            return Invoice(id=iid, tenant_id=1, booking_id=bid, invoice_number=f"INV{iid}", status=status,
                           doc_type="invoice", invoice_kind=kind, amount_due=due, amount_paid=paid,
                           due_date=NOW, share_token=f"tok-{iid}")

        session.add_all([
            inv(1, 1, "booking", 12000, 12000), inv(2, 1, "deposit", 5000, 5000),
            inv(3, 2, "booking", 12000, 4000), inv(4, 2, "deposit", 5000, 0),
            inv(5, 3, "booking", 12000, 12000), inv(6, 3, "deposit", 5000, 5000),
            inv(7, 5, "booking", 12000, 12000),
        ])
        await session.commit()
        for table in ("invoices", "bookings", "booking_charges", "refunds", "contracts"):
            await session.execute(text(f"SELECT setval('{table}_id_seq', 100)"))
        await session.commit()
        yield session


async def _get(db, model, pk):
    db.expire_all()
    return await db.get(model, pk)


async def _money(db, bid):
    from app.models.bookings import Booking
    from app.services.booking_money import booking_money

    return await booking_money(db, await _get(db, Booking, bid))


async def _invoice(db, bid, kind):
    from sqlalchemy import select
    from app.models.invoices import Invoice

    db.expire_all()
    return (await db.execute(
        select(Invoice).where(Invoice.booking_id == bid, Invoice.invoice_kind == kind).order_by(Invoice.id.desc())
    )).scalars().first()


def _charge(kind, amount, note=None):
    from app.routers.booking.closeout import ChargeBody

    return ChargeBody(kind=kind, amount=Decimal(amount), note=note)


# ── deposits ─────────────────────────────────────────────────────────────────

async def test_deposit_comes_with_the_booking_invoice(db):
    from app.models.bookings import Booking, BookingStatus
    from app.services.invoices import ensure_invoice_for_booking

    b = Booking(id=50, booking_number="B50", tenant_id=1, client_id=1, vehicle_id=4, status=BookingStatus.pending,
                service_type="selfdrive", start_date=FUTURE + timedelta(days=30), end_date=FUTURE + timedelta(days=32),
                pickup_at=FUTURE + timedelta(days=30), scheduled_return_at=FUTURE + timedelta(days=32),
                total_amount=Decimal("6000"), deposit_amount=Decimal("3000"))
    db.add(b)
    await db.flush()
    m = await _money(db, 50)
    assert (m.charged, m.rent, m.deposit_asked) == (9000, 6000, 3000)      # before any invoice: still asked
    await ensure_invoice_for_booking(b, db)
    await db.commit()
    dep = await _invoice(db, 50, "deposit")
    assert (dep.amount_due, dep.status.value, dep.notes) == (Decimal("3000.00"), "sent", "Security deposit")
    assert dep.share_token
    m = await _money(db, 50)
    assert (m.charged, m.rent, m.deposit_asked, m.client_owes) == (9000, 6000, 3000, 9000)


async def test_change_the_deposit(db):
    from app.core.errors import ValidationFailedError
    from app.routers.booking.closeout import DepositBody, change_deposit

    await change_deposit(_request(), 2, DepositBody(amount=Decimal("3000")), db=db, current_user=_user())
    assert (await _invoice(db, 2, "deposit")).amount_due == Decimal("3000.00")
    await change_deposit(_request(), 2, DepositBody(amount=Decimal("0")), db=db, current_user=_user())
    assert (await _invoice(db, 2, "deposit")).status.value == "void"     # nothing paid: dropped
    assert (await _money(db, 2)).deposit_asked == 0
    await change_deposit(_request(), 2, DepositBody(amount=Decimal("2500")), db=db, current_user=_user())
    assert (await _invoice(db, 2, "deposit")).amount_due == Decimal("2500.00")  # a new one
    with pytest.raises(ValidationFailedError) as e:                    # booking 1 paid 5,000 of it
        await change_deposit(_request(), 1, DepositBody(amount=Decimal("4000")), db=db, current_user=_user())
    assert e.value.detail["title"] == "Less Than Already Paid"


async def test_cancel_fee_is_worked_out_on_the_rent_only(db):
    from app.models.bookings import CancellationReason
    from app.routers.booking.cancellation import cancel_preview
    from app.services.booking_lifecycle import BookingLifecycleService

    dep = await _invoice(db, 2, "deposit")
    dep.amount_paid, dep.status = Decimal("5000"), dep.status.__class__.paid
    await db.commit()
    p = await cancel_preview(_request(), 2, db=db, current_user=_user())
    assert p.charged == 12000 and {o.reason: o.fee for o in p.options}["no_show"] == 12000
    assert p.kept == 9000                                              # 4,000 rent + 5,000 deposit held
    await BookingLifecycleService.cancel(db, 2, _user(), CancellationReason.no_show)
    assert (await _invoice(db, 2, "deposit")).status.value == "void"
    m = await _money(db, 2)
    assert (m.charged, m.client_owes) == (12000, 3000)                 # the deposit paid toward the fee


async def test_shorter_dates_leave_the_deposit_alone(db):
    from app.models.bookings import Booking
    from app.services.booking_factory import apply_change

    b = await _get(db, Booking, 2)
    await apply_change(db, b, user=_user(), new_return_raw=(FUTURE + timedelta(days=3)).isoformat())
    assert (await _invoice(db, 2, "booking")).amount_due == Decimal("9000.00")
    assert (await _invoice(db, 2, "deposit")).amount_due == Decimal("5000.00")



async def test_overpaid_rent_never_pays_the_deposit(db):
    """The deposit is its own pot (user decision 2026-12-24): rent paid in full,
    deposit unpaid, one day shorter → 3,000 owed back AND 5,000 deposit still owed."""
    from app.models.bookings import Booking
    from app.models.invoices import Invoice
    from app.services.booking_factory import apply_change, quote_change
    from app.services.booking_money import booking_money, refunds_owed

    rent = await _get(db, Invoice, 3)
    rent.amount_paid = Decimal("12000")
    await db.commit()
    b = await _get(db, Booking, 2)
    new_return = (FUTURE + timedelta(days=3)).isoformat()
    q = await quote_change(db, b, new_return_raw=new_return)
    assert (q["money"]["overpaid"], q["money"]["client_owes"]) == (Decimal("3000.00"), Decimal("5000.00"))
    await db.rollback()
    b = await _get(db, Booking, 2)
    await apply_change(db, b, user=_user(), new_return_raw=new_return, refund=Decimal("3000"))
    await db.commit()
    m = await booking_money(db, await _get(db, Booking, 2))
    assert (m.refund_owed, m.client_owes) == (Decimal("3000.00"), Decimal("5000.00"))
    owed = {o.booking_id: o.amount for o in await refunds_owed(db, 1)}
    assert owed.get(2) == Decimal("3000.00")


# ── check-in ─────────────────────────────────────────────────────────────────

async def test_check_in_gives_back_what_the_charges_dont_use(db):
    from sqlalchemy import select
    from app.models.activity_log import ActivityLog
    from app.models.vehicles import Vehicle
    from app.routers.booking.closeout import CheckInBody, CheckInQuoteBody, check_in_booking, check_in_quote
    from app.routers.booking.overview import booking_overview

    q = await check_in_quote(_request(), 3, CheckInQuoteBody(return_mileage=10500, charges=[_charge("fuel", 1500)]),
                             db=db, current_user=_user())
    assert (q.km_driven, q.charges_total, q.deposit_paid, q.deposit_used, q.deposit_back) == (500, 1500, 5000, 1500, 3500)
    assert (q.extras_billed, q.refund_owed, q.client_owes, q.returning) == (0, 3500, 0, False)
    out = await check_in_booking(_request(), 3, CheckInBody(return_mileage=10500, charges=[_charge("fuel", 1500, "Half tank")],
                                 note="Scratch on bumper, no charge"), db=db, current_user=_user())
    assert out.deposit_back == 3500
    dep = await _invoice(db, 3, "deposit")
    assert (dep.amount_due, dep.amount_paid, dep.status.value) == (Decimal("1500.00"), Decimal("5000.00"), "paid")
    m = await _money(db, 3)
    assert (m.refund_owed, m.client_owes, m.deposit_paid) == (3500, 0, 5000)
    car = await _get(db, Vehicle, 3)
    assert (car.current_mileage, car.mileage_due) == (10500, False)
    log = (await db.execute(select(ActivityLog).where(ActivityLog.action == "booking_checked_in"))).scalars().one()
    h = log.summary["headline"]
    assert "Back at 10500 km (500 km driven)." in h and "Fuel KES 1,500" in h and "KES 3,500 to give back" in h
    assert log.summary["note"] == "Scratch on bumper, no charge"
    db.expire_all()
    ov = await booking_overview(_request(), 3, db=db, current_user=_user())
    assert (ov.checkin.km_driven, ov.checkin.checked_in_by_name) == (500, "Mary Admin")
    assert [(c.label, c.amount, c.note) for c in ov.checkin.charges] == [("Fuel", 1500, "Half tank")]
    assert (ov.money.deposit_paid, ov.money.refund_owed) == (5000, 3500)


async def test_charges_above_the_deposit_are_billed(db):
    from app.core.errors import ValidationFailedError
    from app.routers.booking.closeout import CheckInBody, check_in_booking

    with pytest.raises(ValidationFailedError) as e:
        await check_in_booking(_request(), 3, CheckInBody(return_mileage=10200, charges=[_charge("other", 1000)]),
                               db=db, current_user=_user())
    assert e.value.detail["title"] == "Say What It's For"
    await db.rollback()
    await check_in_booking(_request(), 3, CheckInBody(return_mileage=10200, charges=[
        _charge("damage", 6000, "Side mirror"), _charge("other", 1000, "Lost key")]), db=db, current_user=_user())
    extras = await _invoice(db, 3, "extras")
    assert (extras.amount_due, extras.status.value, extras.notes) == (Decimal("2000.00"), "sent", "Extra charges")
    assert extras.share_token
    assert (await _invoice(db, 3, "deposit")).amount_due == Decimal("5000.00")
    m = await _money(db, 3)
    assert (m.client_owes, m.refund_owed, m.extras) == (2000, 0, 2000)


async def test_readings_are_checked(db):
    from app.core.errors import BadRequestError, ValidationFailedError
    from app.routers.booking.closeout import CheckInBody, check_in_booking

    with pytest.raises(ValidationFailedError) as e:
        await check_in_booking(_request(), 3, CheckInBody(return_mileage=9999), db=db, current_user=_user())
    assert "at least 10000 km" in e.value.detail["field_errors"]["return_mileage"].lower()
    await db.rollback()
    with pytest.raises(ValidationFailedError):
        await check_in_booking(_request(), 3, CheckInBody(), db=db, current_user=_user())
    await db.rollback()
    await check_in_booking(_request(), 3, CheckInBody(return_mileage=10000), db=db, current_user=_user())
    with pytest.raises(BadRequestError) as e:
        await check_in_booking(_request(), 3, CheckInBody(return_mileage=10000), db=db, current_user=_user())
    assert e.value.detail["title"] == "Already Checked In"


async def test_add_and_remove_a_charge_after_check_in(db):
    from app.core.errors import AuthorizationError, BadRequestError
    from app.routers.booking.closeout import ChargeBody, CheckInBody, VoidChargeBody, add_charge, check_in_booking, void_charge

    with pytest.raises(BadRequestError):
        await add_charge(_request(), 3, ChargeBody(kind="fine", amount=Decimal("2000")), db=db, current_user=_user())
    await db.rollback()
    await check_in_booking(_request(), 3, CheckInBody(return_mileage=10300), db=db, current_user=_user())
    assert (await _money(db, 3)).refund_owed == 5000
    out = await add_charge(_request(), 3, ChargeBody(kind="fine", amount=Decimal("2000"), note="Speeding"),
                           db=db, current_user=_user("tenant_staff"))
    assert (await _money(db, 3)).refund_owed == 3000
    with pytest.raises(AuthorizationError):
        await void_charge(_request(), 3, out["id"], VoidChargeBody(reason="Paid by client"), db=db,
                          current_user=_user("tenant_staff"))
    await void_charge(_request(), 3, out["id"], VoidChargeBody(reason="Wrong car"), db=db, current_user=_user())
    assert (await _money(db, 3)).refund_owed == 5000


async def test_running_trip_is_returned_and_checked_in(db):
    from app.models.bookings import Booking
    from app.models.vehicles import Vehicle
    from app.routers.booking.closeout import CheckInBody, CheckInQuoteBody, check_in_booking, check_in_quote

    from app.models.users import User

    # The real signed-in user lives in the same session (the route rolls back its dry run).
    user = await _get(db, User, 100)
    q = await check_in_quote(_request(), 1, CheckInQuoteBody(return_mileage=40800), db=db, current_user=user)
    assert (q.returning, q.needs_early_reason, q.km_driven, q.deposit_back) == (True, False, 800, 5000)
    await check_in_booking(_request(), 1, CheckInBody(return_mileage=40800), db=db, current_user=user)
    b = await _get(db, Booking, 1)
    assert (b.status.value, b.return_mileage, b.checked_in_at is not None, b.actual_return_at is not None) == (
        "completed", 40800, True, True)
    car = await _get(db, Vehicle, 1)
    assert (car.status.value, car.current_mileage, car.mileage_due) == ("available", 40800, False)
    assert (await _money(db, 1)).refund_owed == 5000


async def test_ending_early_needs_a_reason(db):
    from app.core.errors import ConflictError
    from app.models.bookings import Booking
    from app.routers.booking.closeout import CheckInBody, CheckInQuoteBody, check_in_booking, check_in_quote

    q = await check_in_quote(_request(), 5, CheckInQuoteBody(), db=db, current_user=_user())
    assert q.needs_early_reason is True and q.deposit_paid == 0
    with pytest.raises(ConflictError):
        await check_in_booking(_request(), 5, CheckInBody(return_mileage=7300), db=db, current_user=_user())
    await db.rollback()
    assert (await _get(db, Booking, 5)).status.value == "active"      # nothing was saved
    await check_in_booking(_request(), 5, CheckInBody(return_mileage=7300, early_end_reason="client_ended_early"),
                           db=db, current_user=_user())
    b = await _get(db, Booking, 5)
    assert (b.status.value, b.early_end_reason, b.return_mileage) == ("completed", "client_ended_early", 7300)


async def test_pickup_reading_at_start(db, monkeypatch):
    from app.core.errors import ValidationFailedError
    from app.models.bookings import Booking, BookingStatus
    from app.models.vehicles import Vehicle
    from app.services import booking_lifecycle as bl

    # The reading rule alone (the other start checks are covered elsewhere).
    async def no_issues(cls, db_, booking):
        return []

    async def nothing(*a, **k):
        return None

    monkeypatch.setattr(bl.BookingLifecycleService, "_start_preconditions", classmethod(no_issues))
    monkeypatch.setattr(bl.BookingLifecycleService, "_create_commission_event", classmethod(nothing))
    monkeypatch.setattr(bl, "sync_trip", nothing)

    with pytest.raises(ValidationFailedError) as e:
        await bl.BookingLifecycleService.start_trip(db, 2, _user(), pickup_mileage=19999)
    assert e.value.detail["field_errors"]["pickup_mileage"] == "At least 20000 km"
    await db.rollback()
    await bl.BookingLifecycleService.start_trip(db, 2, _user(), pickup_mileage=20150)
    b = await _get(db, Booking, 2)
    assert (b.status, b.pickup_mileage) == (BookingStatus.active, 20150)
    assert (await _get(db, Vehicle, 2)).current_mileage == 20150


async def test_public_payment_page_shows_the_deposit(db):
    from app.routers.invoice.public import _build_public_view

    view = await _build_public_view(db, 3)
    assert (view.deposit.amount_due, view.deposit.remaining_balance, view.deposit.token) == (
        Decimal("5000.00"), Decimal("5000.00"), "tok-4")
    assert (await _build_public_view(db, 4)).deposit is None          # the deposit's own page


async def test_money_report_leaves_out_held_deposits(db):
    from app.models.payments import Payment, PaymentMethod, PaymentStatus
    from app.routers.booking.closeout import CheckInBody, check_in_booking
    from app.routers.financials import get_financial_overview

    def pay(pid, invoice_id, amount):
        return Payment(id=pid, invoice_id=invoice_id, tenant_id=1, amount=Decimal(amount), method=PaymentMethod.manual,
                       status=PaymentStatus.completed, paid_at=NOW - timedelta(days=1), recorded_by=100)

    db.add_all([pay(1, 5, 12000), pay(2, 6, 5000)])            # booking 3: rent + deposit
    await db.commit()
    out = await get_financial_overview(_request(), db=db, current_user=_user())
    assert out.revenue_overview.total_revenue == Decimal("12000")      # the deposit is held, not income
    await check_in_booking(_request(), 3, CheckInBody(return_mileage=10100, charges=[_charge("cleaning", 1000)]),
                           db=db, current_user=_user())
    out = await get_financial_overview(_request(), db=db, current_user=_user())
    assert out.revenue_overview.total_revenue == Decimal("13000")      # 1,000 of it paid the cleaning


async def test_dashboard_earnings_follow_the_money_report(db):
    """The Dashboard counts like Financials: deposits held, not earned; every payment, not one page."""
    from app.models.payments import Payment, PaymentMethod, PaymentStatus
    from app.routers.booking.closeout import CheckInBody, check_in_booking
    from app.routers.financials import get_dashboard_earnings, get_financial_overview
    from app.services.earnings import dashboard_windows

    def pay(pid, invoice_id, amount, when=NOW):
        return Payment(id=pid, invoice_id=invoice_id, tenant_id=1, amount=Decimal(amount), method=PaymentMethod.manual,
                       status=PaymentStatus.completed, paid_at=when, recorded_by=100)

    db.add_all([pay(1, 5, 12000), pay(2, 6, 5000)])            # booking 3: rent + deposit, today
    # 60 small rent payments earlier this year: more than one 50-row page of payments
    year_start = dashboard_windows(NOW)["this_year"][0]
    db.add_all([pay(100 + n, 7, 100, when=year_start + timedelta(minutes=n)) for n in range(60)])
    await db.commit()

    out = await get_dashboard_earnings(_request(), db=db, current_user=_user())
    assert out.this_week >= Decimal("12000") and out.this_month >= Decimal("12000")
    assert out.this_year == Decimal("18000")                    # 12,000 rent + 60 x 100, no deposit
    assert out.waiting_to_be_paid == Decimal("13000")           # booking 2: 8,000 rent + 5,000 deposit

    await check_in_booking(_request(), 3, CheckInBody(return_mileage=10100, charges=[_charge("cleaning", 1000)]),
                           db=db, current_user=_user())
    out = await get_dashboard_earnings(_request(), db=db, current_user=_user())
    assert out.this_year == Decimal("19000")                    # 1,000 of the deposit paid the cleaning
    report = await get_financial_overview(_request(), db=db, current_user=_user())
    assert report.revenue_overview.total_revenue == out.this_year   # both screens agree
    assert report.revenue_overview.avg_monthly_revenue == report.revenue_overview.avg_monthly_revenue.quantize(Decimal("1"))


async def test_dashboard_periods_compare_like_with_like():
    from app.core.timeutils import PLATFORM_TZ
    from app.services.earnings import dashboard_windows

    w = dashboard_windows(datetime(2026, 12, 31, 14, 0, tzinfo=PLATFORM_TZ))   # a Thursday
    assert w["this_week"] == (datetime(2026, 12, 28, tzinfo=PLATFORM_TZ), datetime(2027, 1, 1, tzinfo=PLATFORM_TZ))
    assert w["last_week_so_far"] == (datetime(2026, 12, 21, tzinfo=PLATFORM_TZ), datetime(2026, 12, 25, tzinfo=PLATFORM_TZ))
    assert w["last_month_so_far"] == (datetime(2026, 11, 1, tzinfo=PLATFORM_TZ), datetime(2026, 12, 1, tzinfo=PLATFORM_TZ))
    assert w["last_year_so_far"] == (datetime(2025, 1, 1, tzinfo=PLATFORM_TZ), datetime(2026, 1, 1, tzinfo=PLATFORM_TZ))
    m = dashboard_windows(datetime(2027, 3, 10, 9, 0, tzinfo=PLATFORM_TZ))
    assert m["last_month_so_far"] == (datetime(2027, 2, 1, tzinfo=PLATFORM_TZ), datetime(2027, 2, 11, tzinfo=PLATFORM_TZ))


# ── the client's payment link: never more than is left ───────────────────────

async def test_client_can_never_report_more_than_is_left(db):
    """Rent and deposit are separate bills, each capped at what's left on it; one
    report at a time (user rule 2026-12-24: "not a shilling more")."""
    from fastapi import BackgroundTasks

    from app.core.errors import BadRequestError, ValidationFailedError
    from app.routers.invoice.public import record_payment_public
    from app.schemas.invoice import PublicPaymentCreate

    async def pay(token, amount, method="mpesa", reference="QFG34HJ8LX"):
        return await record_payment_public(
            _request(), token, PublicPaymentCreate(amount=Decimal(amount), method=method, reference=reference),
            BackgroundTasks(), db=db,
        )

    # Rent bill: 12,000 asked, 4,000 paid → 8,000 left. The deposit bill: 5,000.
    with pytest.raises(ValidationFailedError):
        await pay("tok-3", "8000.01")
    await db.rollback()
    with pytest.raises(ValidationFailedError):
        await pay("tok-4", "5001")              # the deposit can't take rent money either
    await db.rollback()
    view = await pay("tok-3", "8000")           # exactly what's left is fine
    assert float(view.pending_amount) == 8000
    with pytest.raises(BadRequestError):
        await pay("tok-3", "1")                 # one report at a time
    await db.rollback()
    # Bank or cash: the reference is optional on the server (the page asks first).
    view = await pay("tok-4", "5000", method="bank", reference=None)
    assert float(view.pending_amount) == 5000
