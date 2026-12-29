"""Edit booking: only what really changed moves the price, and the invoice and
contract follow (2026-12-29). Same agency and booking as test_contract_price.

Needs a THROWAWAY Postgres: see tests/_realdb.py.
"""
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D

import pytest
from sqlalchemy import select

from _realdb import requires_test_db
from test_contract_price import PICKUP, RETURN, _discount, _load, _request, _sign, _user, _versions, db  # noqa: F401

pytestmark = [pytest.mark.asyncio, requires_test_db]


@pytest.fixture(autouse=True)
def _no_cache(monkeypatch):
    from app.routers.booking import management_lifecycle as route

    async def nothing(_tenant_id):
        return None

    for name in ("invalidate_booking_cache", "invalidate_invoice_cache", "invalidate_contract_cache"):
        monkeypatch.setattr(route, name, nothing)


async def _call(db, name, fields):
    from app.routers.booking import management_lifecycle as route
    from app.schemas.booking import BookingUpdate

    db.expire_all()
    return await getattr(route, name).__wrapped__(_request(), 1, BookingUpdate(**fields), db=db, current_user=_user())


async def _edit(db, **fields):
    await _call(db, "update_booking", fields)
    return (await _load(db))[1]


async def _quote(db, **fields):
    from app.schemas.booking import EditQuoteOut

    return EditQuoteOut.model_validate(await _call(db, "quote_booking_edit", fields))


async def _set(db, model, pk, **fields):
    row = await db.get(model, pk)
    for key, value in fields.items():
        setattr(row, key, value)
    await db.commit()


async def _invoice(db, **fields):
    """The booking's invoice: 17,000 unless the fields say otherwise."""
    from app.models.invoices import Invoice, InvoiceStatus

    base = dict(tenant_id=1, booking_id=1, invoice_number="I1", doc_type="invoice", invoice_kind="booking",
                status=InvoiceStatus.sent, amount_due=D("17000"), amount_paid=D(0),
                currency_code="KES", due_date=RETURN)
    db.add(Invoice(**{**base, **fields}))
    await db.commit()


async def _invoices(db):
    from app.models.invoices import Invoice

    db.expire_all()
    return (await db.execute(select(Invoice).order_by(Invoice.id))).scalars().all()


async def _paid(db, amount):
    from app.models.invoices import InvoiceStatus
    from app.models.payments import Payment, PaymentMethod, PaymentStatus

    invoice = (await _invoices(db))[0]
    db.add(Payment(tenant_id=1, invoice_id=invoice.id, amount=D(amount), currency_code="KES",
                   method=PaymentMethod.mpesa, status=PaymentStatus.completed, paid_at=datetime.now(timezone.utc)))
    invoice.amount_paid = D(amount)
    invoice.status = InvoiceStatus.paid if D(amount) >= invoice.amount_due else InvoiceStatus.partial
    await db.commit()


def _live_total(invoices):
    return sum(i.amount_due for i in invoices if i.status.value != "void" and i.invoice_kind != "deposit")


async def test_saving_without_changes_does_nothing(db):
    await _invoice(db)
    await _sign(db)
    # What the old form sends: every field, times without seconds.
    b = await _edit(db, client_id=1, vehicle_id=1, service_type="selfdrive", pickup_at=PICKUP,
                    scheduled_return_at=RETURN, pickup_location=None, return_location=None, destination=None)
    assert b.total_amount == D("17000") and not await _versions(db)
    assert _live_total(await _invoices(db)) == D("17000")


async def test_longer_dates_keep_the_delivery_and_move_the_invoice(db):
    await _invoice(db)
    q = await _quote(db, scheduled_return_at=RETURN + timedelta(days=2))
    assert (q.price_before, q.price_after, q.days_after) == (D("17000"), D("27000"), 5)
    assert q.money.client_owes >= D("27000") and q.contract == "updates"
    assert (await _load(db))[1].total_amount == D("17000")          # asking saved nothing
    b = await _edit(db, scheduled_return_at=RETURN + timedelta(days=2))
    assert b.total_amount == b.computed_total == D("27000") and b.billable_days == 5
    assert b.end_date == b.scheduled_return_at == RETURN + timedelta(days=2)
    assert _live_total(await _invoices(db)) == D("27000")


async def test_a_discount_stays(db):
    await _discount(db, "15000", "Regular")
    q = await _quote(db, scheduled_return_at=RETURN + timedelta(days=1))
    assert (q.price_before, q.price_after) == (D("15000"), D("20000"))   # what the client is charged
    await _edit(db, scheduled_return_at=RETURN + timedelta(days=1))
    assert _live_total(await _invoices(db)) == D("20000")


async def test_moved_dates_same_length_move_the_due_date_only(db):
    await _invoice(db)
    b = await _edit(db, pickup_at=PICKUP + timedelta(days=1), scheduled_return_at=RETURN + timedelta(days=1))
    assert b.total_amount == D("17000") and b.start_date == b.pickup_at == PICKUP + timedelta(days=1)
    (invoice,) = await _invoices(db)
    assert invoice.amount_due == D("17000")
    assert invoice.due_date == RETURN + timedelta(days=1)


@pytest.mark.parametrize("new_rate, total, rate", [(None, "17000", "5000"), (True, "23000", "7000")])
async def test_another_car_keeps_the_price_or_takes_its_rate(db, new_rate, total, rate):
    from app.models.vehicles import Vehicle

    await _set(db, Vehicle, 2, daily_rate=D("7000"))
    await _invoice(db)
    q = await _quote(db, vehicle_id=2)
    assert (q.rate_choice.agreed_total, q.rate_choice.new_total) == (D("17000"), D("23000"))
    b = await _edit(db, vehicle_id=2, use_new_rate=new_rate)
    assert (b.vehicle_id, b.total_amount, b.daily_rate) == (2, D(total), D(rate))
    assert _live_total(await _invoices(db)) == D(total)


async def test_another_car_brings_its_own_checklist(db):
    b = await _edit(db, vehicle_id=2)
    contract, _ = await _load(db)
    assert b.vehicle_id == 2
    assert "Radio" in str(contract.handover_items) and contract.handover_signed_at is None


async def test_no_saved_rate_uses_the_old_cars_rate(db):
    from app.models.bookings import Booking
    from app.models.vehicles import Vehicle

    await _set(db, Booking, 1, daily_rate=None)
    await _set(db, Vehicle, 2, daily_rate=D("7000"))
    b = await _edit(db, vehicle_id=2)
    assert b.total_amount == D("17000") and b.daily_rate == D("5000")


async def test_signed_contract_is_kept_and_a_new_version_goes_out(db):
    await _invoice(db)
    await _sign(db)
    q = await _quote(db, vehicle_id=2)
    assert q.contract == "resign"
    await _edit(db, vehicle_id=2)
    contract, _ = await _load(db)
    (kept,) = await _versions(db)
    assert not contract.signed_by_client and contract.handover_signed_at is None
    assert kept.version == 1 and contract.share_token == "ctok"


async def test_new_places_leave_the_signature(db):
    await _sign(db)
    assert (await _quote(db, destination="Naivasha")).contract == "kept"
    b = await _edit(db, destination="Naivasha")
    contract, _ = await _load(db)
    assert b.destination == "Naivasha" and contract.signed_by_client and not await _versions(db)


@pytest.mark.parametrize("refund", ["0", "2000", "5000"])
async def test_a_lower_price_asks_what_goes_back(db, refund):
    from app.core.errors import ValidationFailedError
    from app.models.refunds import Refund, RefundKind
    from app.services.booking_money import booking_money

    await _invoice(db)
    await _paid(db, "17000")
    shorter = RETURN - timedelta(days=1)
    assert (await _quote(db, scheduled_return_at=shorter)).money.overpaid == D("5000")
    with pytest.raises(ValidationFailedError):
        await _edit(db, scheduled_return_at=shorter)
    await db.rollback()
    assert (await _load(db))[1].total_amount == D("17000")          # refused: nothing saved
    b = await _edit(db, scheduled_return_at=shorter, refund=D(refund))
    assert b.total_amount == D("12000")
    kept = (await db.execute(select(Refund).where(Refund.kind == RefundKind.kept))).scalars().all()
    assert sum((r.amount for r in kept), D(0)) == D("5000") - D(refund)
    assert (await booking_money(db, b)).refund_owed == D(refund)


async def test_changing_places_never_asks_for_a_refund(db):
    await _invoice(db)
    await _paid(db, "18000")                                        # already 1,000 over
    assert (await _quote(db, destination="Thika")).money.overpaid == 0
    assert (await _edit(db, destination="Thika")).destination == "Thika"


async def test_a_self_drive_driver_stays(db):
    from app.models.bookings import Booking
    from app.models.drivers import Driver, DriverEmploymentType

    db.add(Driver(id=1, tenant_id=1, full_name="Own Driver", phone="+254700000009", id_number="D1", dl_number="DL1",
                  employment_type=DriverEmploymentType.client))
    await db.commit()
    await _set(db, Booking, 1, driver_id=1)
    b = await _edit(db, scheduled_return_at=RETURN + timedelta(days=1))
    assert b.driver_id == 1 and b.total_amount == D("22000")


async def test_another_service_takes_its_own_price(db):
    from app.models.vehicles import Vehicle

    await _set(db, Vehicle, 1, supports_airport_transfer=True, airport_transfer_base_rate=D("6000"))
    b = await _edit(db, service_type="airport_transfer")
    assert b.total_amount == D("8000") and b.daily_rate == D("6000")   # 6,000 + the 2,000 delivery


async def test_a_running_trip_keeps_its_car_and_pickup(db):
    from app.core.errors import ConflictError
    from app.models.bookings import Booking, BookingStatus

    start = datetime.now(timezone.utc) - timedelta(days=1)
    await _set(db, Booking, 1, status=BookingStatus.active, pickup_at=start, start_date=start)
    for change in ({"vehicle_id": 2}, {"pickup_at": start + timedelta(hours=5)}):
        with pytest.raises(ConflictError):
            await _edit(db, **change)
        await db.rollback()


async def test_a_cancelled_booking_cannot_be_edited(db):
    from app.core.errors import BadRequestError
    from app.models.bookings import Booking, BookingStatus

    await _set(db, Booking, 1, status=BookingStatus.cancelled)
    with pytest.raises(BadRequestError):
        await _edit(db, destination="Thika")


async def test_history_says_what_changed(db):
    from app.models.activity_log import ActivityLog

    await _edit(db, vehicle_id=2, scheduled_return_at=RETURN + timedelta(days=1))
    logs = (await db.execute(select(ActivityLog).where(ActivityLog.action == "update_booking"))).scalars().all()
    assert len(logs) == 1
    headline = logs[0].summary["headline"]
    assert "KAA 001A to KAB 002B" in headline and "Price up KES 5,000 to KES 22,000" in headline
