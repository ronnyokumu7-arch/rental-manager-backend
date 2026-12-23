"""Guided cancel: the agency's rule suggests a fee, staff may change it, and the
booking's money is settled (invoices trimmed to the fee or voided, links stop,
unsigned contract voided, refund owed appears by itself).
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


def _user(tenant_id: int = 1, role: str = "tenant_admin", owner: bool = False):
    from app.models.users import UserRole

    return SimpleNamespace(id=100, role=UserRole(role), tenant_id=tenant_id, is_tenant_owner=owner,
                           full_name="Mary Admin")


@pytest_asyncio.fixture
async def db():
    import app.models.airport_transfer  # noqa: F401  (Booking refers to it by name)

    tables = ["tenants", "users", "clients", "vehicles", "bookings", "invoices", "payments", "refunds",
              "activity_logs", "contracts", "tenant_profiles"]
    async with fresh_database(tables, autoflush=False) as (session, _engine):
        from app.models.bookings import Booking, BookingStatus
        from app.models.clients import Client, ClientStatus
        from app.models.contracts import Contract, ContractStatus
        from app.models.invoices import Invoice, InvoiceStatus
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

        def booking(bid, hours_to_pickup, status=BookingStatus.confirmed):
            start = NOW + timedelta(hours=hours_to_pickup)
            return Booking(id=bid, booking_number=f"B{bid}", tenant_id=1, client_id=1, vehicle_id=1, status=status,
                           start_date=start, pickup_at=start, end_date=start + timedelta(days=3),
                           daily_rate=Decimal("3000"), billable_days=3, total_amount=Decimal("9000"))

        # 1: paid in full, pickup in 10 hours, unsigned contract with a link.
        # 2: paid in full, pickup in 3 days, client already signed the contract.
        # 3: no invoice at all, pickup was 2 hours ago (no-show).
        session.add_all([booking(1, 10), booking(2, 72), booking(3, -2)])
        await session.commit()
        session.add_all([
            Invoice(id=1, tenant_id=1, booking_id=1, invoice_number="INV1", status=InvoiceStatus.paid,
                    amount_due=Decimal("9000"), amount_paid=Decimal("9000"), due_date=NOW, share_token="tok-1"),
            Invoice(id=2, tenant_id=1, booking_id=2, invoice_number="INV2", status=InvoiceStatus.paid,
                    amount_due=Decimal("9000"), amount_paid=Decimal("9000"), due_date=NOW),
            Invoice(id=3, tenant_id=1, booking_id=2, invoice_number="Q2", status=InvoiceStatus.sent,
                    doc_type="quotation", amount_due=Decimal("9000"), amount_paid=Decimal("0"), due_date=NOW),
            Contract(id=1, tenant_id=1, booking_id=1, contract_number="C1", status=ContractStatus.sent,
                     share_token="ctok-1"),
            Contract(id=2, tenant_id=1, booking_id=2, contract_number="C2", status=ContractStatus.sent,
                     signed_by_client=True),
        ])
        await session.commit()
        # Rows above use fixed ids: move the id counters past them.
        from sqlalchemy import text
        for table in ("invoices", "contracts"):
            await session.execute(text(f"SELECT setval('{table}_id_seq', 100)"))
        await session.commit()
        yield session


async def _get(db, model, pk):
    db.expire_all()
    return await db.get(model, pk)


async def _money(db, booking_id):
    from app.models.bookings import Booking
    from app.services.booking_money import booking_money

    return await booking_money(db, await _get(db, Booking, booking_id))


async def test_rule_suggestions_follow_the_clock(db):
    from app.models.bookings import Booking, CancellationReason as R
    from app.services.cancellation import CancelRules, suggest_fee

    rules = CancelRules()
    b1, b2, b3 = [await db.get(Booking, i) for i in (1, 2, 3)]
    charged = Decimal("9000")
    assert suggest_fee(b2, R.client_cancelled, rules, charged, NOW).fee == 0      # 3 days ahead: free
    late = suggest_fee(b1, R.client_cancelled, rules, charged, NOW)                # 10 hours ahead
    assert late.fee == 3000 and "24-hour window: 1 day's rental" in late.rule
    assert suggest_fee(b3, R.client_cancelled, rules, charged, NOW).fee == 3000   # after pickup time
    assert suggest_fee(b1, R.no_show, rules, charged, NOW).fee == 9000
    assert suggest_fee(b1, R.agency_cancelled, rules, charged, NOW).fee == 0
    own = CancelRules(free_hours=6, late_fee_days=Decimal("0.5"), no_show_percent=50)
    assert suggest_fee(b1, R.client_cancelled, own, charged, NOW).fee == 0        # 10h > 6h: free
    assert suggest_fee(b3, R.client_cancelled, own, charged, NOW).fee == 1500
    assert suggest_fee(b1, R.no_show, own, charged, NOW).fee == 4500


async def test_late_client_cancel_keeps_one_day_and_owes_the_rest(db):
    from sqlalchemy import select
    from app.models.activity_log import ActivityLog
    from app.models.bookings import Booking, CancellationReason
    from app.models.contracts import Contract, ContractStatus
    from app.models.invoices import Invoice, InvoiceStatus
    from app.services.booking_lifecycle import BookingLifecycleService

    out = await BookingLifecycleService.cancel(db, 1, _user(), CancellationReason.client_cancelled,
                                               refund=Decimal("6000"))
    assert out.status.value == "cancelled"
    inv = await _get(db, Invoice, 1)
    assert (inv.amount_due, inv.amount_paid, inv.status, inv.invoice_kind) == (
        Decimal("3000"), Decimal("9000"), InvoiceStatus.paid, "cancellation")
    m = await _money(db, 1)
    assert (m.charged, m.refund_owed, m.client_owes) == (3000, 6000, 0)
    c = await _get(db, Contract, 1)
    assert c.status == ContractStatus.void and c.share_token is None
    log = (await db.execute(select(ActivityLog).where(ActivityLog.action == "booking_cancel_settled"))).scalars().one()
    assert "Cancelled by the client. Cancellation fee KES 3,000. KES 6,000 to pay back" in log.summary["headline"]
    assert (await _get(db, Booking, 1)).cancellation_reason == "client_cancelled"


async def test_agency_cancel_voids_everything_and_keeps_signed_contract(db):
    from app.models.bookings import CancellationReason
    from app.models.contracts import Contract, ContractStatus
    from app.models.invoices import Invoice, InvoiceStatus
    from app.services.booking_lifecycle import BookingLifecycleService

    await BookingLifecycleService.cancel(db, 2, _user(), CancellationReason.agency_cancelled, refund=Decimal("9000"))
    assert (await _get(db, Invoice, 2)).status == InvoiceStatus.void
    assert (await _get(db, Invoice, 3)).status == InvoiceStatus.void     # the quotation link stops too
    m = await _money(db, 2)
    assert (m.charged, m.received, m.refund_owed) == (0, 9000, 9000)
    assert (await _get(db, Contract, 2)).status == ContractStatus.sent   # client signed: kept as the record


async def test_staff_can_change_the_fee_within_limits(db):
    from app.core.errors import BadRequestError
    from app.models.bookings import Booking, BookingStatus, CancellationReason
    from app.services.booking_lifecycle import BookingLifecycleService

    with pytest.raises(BadRequestError):
        await BookingLifecycleService.cancel(db, 1, _user(), CancellationReason.client_cancelled, fee=Decimal("9001"))
    await db.rollback()
    assert (await _get(db, Booking, 1)).status == BookingStatus.confirmed
    await BookingLifecycleService.cancel(db, 1, _user(), CancellationReason.client_cancelled, fee=Decimal("1000"),
                                         note="Regular client", refund=Decimal("8000"))
    assert (await _money(db, 1)).refund_owed == 8000


async def test_cancel_needs_a_refund_choice(db):
    from app.core.errors import ValidationFailedError
    from app.models.bookings import CancellationReason
    from app.services.booking_lifecycle import BookingLifecycleService

    with pytest.raises(ValidationFailedError) as e:
        await BookingLifecycleService.cancel(db, 1, _user(), CancellationReason.client_cancelled)
    assert e.value.detail["title"] == "Choose a Refund"
    await db.rollback()
    await BookingLifecycleService.cancel(db, 1, _user(), CancellationReason.client_cancelled, refund=Decimal("0"))
    m = await _money(db, 1)
    assert (m.charged, m.kept_no_refund, m.refund_owed) == (3000, 6000, 0)


async def test_no_show_without_invoice_bills_the_fee(db):
    from sqlalchemy import select
    from app.models.bookings import CancellationReason
    from app.models.invoices import Invoice, InvoiceStatus
    from app.services.booking_lifecycle import BookingLifecycleService

    await BookingLifecycleService.cancel(db, 3, _user(), CancellationReason.no_show)
    inv = (await db.execute(select(Invoice).where(Invoice.booking_id == 3))).scalars().one()
    assert (inv.amount_due, inv.status, inv.invoice_kind) == (Decimal("9000"), InvoiceStatus.sent, "cancellation")
    m = await _money(db, 3)
    assert (m.client_owes, m.refund_owed) == (9000, 0)


async def test_free_cancel_without_invoice_owes_nothing(db):
    # Booking 3 has no invoice: its price must not show as owed once cancelled free,
    # neither on the booking nor in the agency's "money to pay back" list.
    from app.models.bookings import CancellationReason
    from app.services.booking_lifecycle import BookingLifecycleService
    from app.services.booking_money import refunds_owed

    assert (await _money(db, 3)).client_owes == 9000          # still live: its price is owed
    await BookingLifecycleService.cancel(db, 3, _user(), CancellationReason.agency_cancelled)
    m = await _money(db, 3)
    assert (m.charged, m.client_owes, m.refund_owed) == (0, 0, 0)
    assert await refunds_owed(db, 1) == []
    from sqlalchemy import select
    from app.models.activity_log import ActivityLog
    log = (await db.execute(select(ActivityLog).where(ActivityLog.action == "booking_cancel_settled"))).scalars().one()
    assert log.summary["headline"] == "Cancelled by the agency. No cancellation fee."


async def test_client_portal_cancel_uses_the_rule(db):
    from app.models.bookings import Booking, CancellationReason
    from app.services.booking_lifecycle import BookingLifecycleService

    b = await _get(db, Booking, 1)
    await BookingLifecycleService.cancel_client(db, b, CancellationReason.client_cancelled)
    await db.commit()
    assert (await _money(db, 1)).refund_owed == 6000


async def test_preview_matches_the_cancel(db):
    from app.routers.booking.cancellation import CancelPreviewOut, cancel_preview

    out = await cancel_preview(_request(), 1, db=db, current_user=_user())
    CancelPreviewOut.model_validate(out)
    fees = {o.reason: o.fee for o in out.options}
    assert fees == {"client_cancelled": 3000, "no_show": 9000, "agency_cancelled": 0}
    assert (out.charged, out.kept, out.has_contract, out.contract_signed) == (9000, 9000, True, False)
    assert 9 < out.hours_before_pickup < 10.1


async def test_rules_endpoint(db):
    from app.core.errors import AuthorizationError, BadRequestError
    from app.models.bookings import Booking, CancellationReason as R
    from app.models.tenant_profile import TenantProfile
    from app.routers.cancellation_rules import CancelRulesBody, get_rules, put_rules
    from app.services.cancellation import rules_for, suggest_fee

    assert (await get_rules(_request(), db=db, current_user=_user())).free_hours == 24
    body = CancelRulesBody(free_hours=6, late_fee_days=Decimal("0.5"), no_show_percent=50)
    with pytest.raises(BadRequestError):  # no business profile yet
        await put_rules(_request(), body, db=db, current_user=_user())
    db.add(TenantProfile(tenant_id=1, company_name="Agency 1"))
    await db.commit()
    with pytest.raises(AuthorizationError):
        await put_rules(_request(), body, db=db, current_user=_user(role="tenant_staff"))
    out = await put_rules(_request(), body, db=db, current_user=_user())
    assert (out.free_hours, out.late_fee_days, out.no_show_percent) == (6, Decimal("0.5"), 50)
    rules = await rules_for(db, 1)
    b3 = await _get(db, Booking, 3)
    assert suggest_fee(b3, R.client_cancelled, rules, Decimal("9000"), NOW).fee == 1500
    assert (await rules_for(db, 2)).free_hours == 24   # another agency keeps the defaults
