"""A total set by hand is the price, as typed; the booking keeps its own price and
daily rate; only a lower total is a discount; prices have no cents (user decision
2026-12-31, after KES 13,000 over 3 days became 4,333.33 a day and then 12,999.99).

The first half needs a THROWAWAY Postgres: see tests/_realdb.py.
"""
from datetime import timedelta
from decimal import Decimal as D
from types import SimpleNamespace

import pytest
from pydantic import TypeAdapter, ValidationError

from _realdb import requires_test_db
from test_contract_price import PICKUP, RETURN, _discount, _load, _request, _user, db  # noqa: F401
from test_discount_settles_invoice import _invoice

from app.core.errors import BadRequestError
from app.core.money import NO_CENTS, WholeMoney, whole

realdb = [requires_test_db, pytest.mark.asyncio]


def real(fn):
    for mark in realdb:
        fn = mark(fn)
    return fn


async def _patch(db, **fields):
    """Edit the booking's invoice as PATCH /invoices/{id} does."""
    from app.routers.invoice.admin import update_invoice
    from app.schemas.invoice import InvoiceUpdate

    invoice = await _invoice(db)
    return await update_invoice(_request(), invoice.id, InvoiceUpdate(**fields), db=db, current_user=_user())


async def _untouched(db):
    _c, booking = await _load(db)
    assert (booking.daily_rate, booking.total_amount, booking.computed_total) == (D("5000"), D("17000"), D("17000"))
    return booking


async def _money(db):
    from app.services.booking_money import booking_money

    _c, booking = await _load(db)
    return await booking_money(db, booking)


# ------------------------------------------------------------ a total set by hand
@real
async def test_a_higher_total_is_the_price_with_no_discount(db):
    # 20,000 over 3 days has no whole daily rate: the case that used to lose a cent.
    await _discount(db, "20000", reason="Not a discount")
    invoice = await _invoice(db)
    assert (invoice.amount_due, invoice.discount_amount, invoice.discount_percent) == (D("20000"), 0, 0)
    assert invoice.discount_reason is None
    booking = await _untouched(db)
    assert booking.manually_adjusted
    money = await _money(db)
    assert (money.original_price, money.price_change, money.discount, money.rent) == (D("17000"), D("3000"), 0, D("20000"))


@real
async def test_a_lower_total_is_a_discount_off_the_original_price(db):
    await _discount(db, "16000", reason="Returning client")
    invoice = await _invoice(db)
    assert (invoice.amount_due, invoice.discount_amount, invoice.discount_reason) == (D("16000"), D("1000"), "Returning client")
    await _untouched(db)
    money = await _money(db)
    assert (money.original_price, money.price_change, money.discount, money.rent) == (D("17000"), 0, D("1000"), D("16000"))


@real
async def test_changing_the_total_again_always_compares_with_the_original(db):
    await _discount(db, "20000")
    await _discount(db, "18000")          # lower than last time, still above the original: no discount
    assert (await _invoice(db)).discount_amount == 0
    await _discount(db, "15000")
    assert (await _invoice(db)).discount_amount == D("2000")
    await _discount(db, "17000")          # back to the original
    assert (await _invoice(db)).discount_amount == 0
    assert (await _untouched(db)).manually_adjusted is False


@real
@pytest.mark.parametrize("fields,due,discount", [
    ({"amount_due": D("20000")}, "20000", "0"),
    ({"amount_due": D("16000")}, "16000", "1000"),       # used to lower the booking and record no discount
    ({"discount_percent": D("10")}, "15300", "1700"),
    ({"discount_amount": D("500")}, "16500", "500"),
])
async def test_editing_the_invoice_follows_the_same_rule(db, fields, due, discount):
    await _discount(db, "17000")
    await _patch(db, **fields)
    invoice = await _invoice(db)
    assert (invoice.amount_due, invoice.discount_amount) == (D(due), D(discount))
    await _untouched(db)


@real
async def test_editing_only_the_note_leaves_the_price_alone(db):
    await _discount(db, "16000", reason="Loyal")
    await _patch(db, notes="Bring the spare key")
    invoice = await _invoice(db)
    assert (invoice.amount_due, invoice.discount_amount, invoice.discount_reason) == (D("16000"), D("1000"), "Loyal")


@real
async def test_the_total_cannot_go_below_what_was_paid(db):
    await _discount(db, "17000")
    invoice = await _invoice(db)
    invoice.amount_paid = D("10000")
    await db.commit()
    with pytest.raises(BadRequestError, match="lower than the amount already paid"):
        await _patch(db, amount_due=D("9000"))


@real
async def test_a_deposit_edit_never_touches_the_booking_price(db):
    from sqlalchemy import select

    from app.models.invoices import Invoice
    from app.routers.invoice.admin import update_invoice
    from app.schemas.invoice import InvoiceUpdate

    await _discount(db, "17000")
    deposit = (await db.execute(select(Invoice).where(Invoice.invoice_kind == "deposit"))).scalars().first()
    out = await update_invoice(_request(), deposit.id, InvoiceUpdate(amount_due=D("3000")), db=db, current_user=_user())
    assert (out.amount_due, out.discount_amount) == (D("3000"), 0)
    await _untouched(db)          # it used to become the booking's price


@real
async def test_extra_days_are_added_to_the_fixed_total(db):
    from app.services.invoices import match_invoices_to_change

    await _discount(db, "20000")
    _c, booking = await _load(db)
    booking.total_amount = D("22000")      # one more day at the rate on file
    await match_invoices_to_change(booking, db, D("5000"))
    await db.commit()
    invoice = await _invoice(db)
    assert (invoice.amount_due, invoice.discount_amount) == (D("25000"), 0)


@real
async def test_the_client_moving_the_dates_leaves_no_old_discount(db):
    from app.routers.invoice.public import ReschedulePayload, reschedule_booking_public

    await _discount(db, "15000", reason="For 3 days")
    invoice = await _invoice(db)
    invoice.share_token = "itok"
    await db.commit()
    try:
        await reschedule_booking_public(
            _request(), "itok", ReschedulePayload(pickup_at=PICKUP, scheduled_return_at=RETURN + timedelta(days=1)), db=db)
    except Exception as e:           # the reply page needs tables this test doesn't build; the change is saved first
        if "does not exist" not in str(e):
            raise
        await db.rollback()
    from sqlalchemy import select

    from app.models.invoices import Invoice

    db.expire_all()
    invoice = (await db.execute(select(Invoice).where(Invoice.share_token == "itok"))).scalars().first()
    assert (invoice.amount_due, invoice.discount_amount, invoice.discount_reason) == (D("22000"), 0, None)


@real
# Higher: the rental line carries the new price (no "Price adjustment" for the client).
# Lower: the rate on file stays and the discount shows on its own.
@pytest.mark.parametrize("total,detail,rental", [
    ("20000", "3 days × 6,000", D("18000")),
    ("20001", "3 days", D("18001")),
    ("16000", "3 days × 5,000", D("15000")),
])
async def test_client_page_and_contract_show_the_price(db, total, detail, rental):
    from sqlalchemy import select

    from app.models.invoices import Invoice
    from app.models.vehicles import Vehicle
    from app.services import contract_price
    from app.services.invoice_pdf import public_price_lines

    await _discount(db, total)
    _c, booking = await _load(db)
    vehicle = await db.get(Vehicle, 1)
    invoice = (await db.execute(select(Invoice).where(Invoice.invoice_kind == "booking"))).scalars().first()
    lines = public_price_lines(invoice, booking, vehicle, None)
    assert lines[0]["detail"] == detail and lines[0]["amount"] == rental
    assert "Price adjustment" not in {ln["label"] for ln in lines}
    contract = await contract_price.live_price(db, booking, vehicle, None)
    assert [D(ln["amount"]) for ln in contract["lines"]] == [ln["amount"] for ln in lines]
    assert D(contract["total"]) == D(total)


# ----------------------------------------------------------------- no cents
def test_whole_rounds_to_the_shilling():
    assert [whole(D(v)) for v in ("12999.99", "10.50", "10.49", "0")] == [D("13000"), D("11"), D("10"), D("0")]


def test_whole_money_refuses_cents():
    check = TypeAdapter(WholeMoney).validate_python
    assert check("13000.00") == D("13000")
    with pytest.raises(ValidationError, match=NO_CENTS):
        check("4333.33")


def _vehicle_update(**f):
    from app.schemas.vehicle import VehicleUpdate

    return VehicleUpdate(**f)


def _invoice_total(**f):
    from app.routers.booking.invoices import GenerateInvoicePayload

    return GenerateInvoicePayload(**f)


def _driver_update(**f):
    from app.schemas.driver import DriverUpdate

    return DriverUpdate(**f)


def _cancel(**f):
    from app.schemas.booking import CancelBookingPayload

    return CancelBookingPayload(reason="client_cancelled", **f)


@pytest.mark.parametrize("make,field", [
    (_vehicle_update, "daily_rate"), (_vehicle_update, "monthly_rate"), (_vehicle_update, "deposit_amount"),
    (_invoice_total, "adjusted_total"), (_driver_update, "daily_fee"), (_cancel, "fee"),
])
def test_typed_prices_have_no_cents(make, field):
    assert getattr(make(**{field: "4500"}), field) == D("4500")
    with pytest.raises(ValidationError, match=NO_CENTS):
        make(**{field: "4500.50"})


def test_an_older_car_with_cents_can_still_be_read():
    from app.schemas.vehicle import VehicleBase, VehicleOut

    assert "whole_shillings" not in VehicleBase.__pydantic_decorators__.field_validators
    assert "whole_shillings" not in VehicleOut.__pydantic_decorators__.field_validators


def test_payments_are_recorded_as_they_came_in():
    from app.schemas.payment import PaymentCreate

    amount = PaymentCreate.model_fields["amount"]
    assert not any(getattr(m, "func", None) for m in amount.metadata)


def test_worked_out_prices_have_no_cents():
    from app.models.bookings import CancellationReason
    from app.services.cancellation import CancelRules, suggest_fee
    from app.services.invoices import calculate_invoice_discount
    from app.services.pricing_selfdrive import quote_selfdrive

    assert quote_selfdrive(PICKUP, RETURN, D("4333.33")).total == D("13000")
    for percent in ("7.5", "33.333333", "12.121212"):
        due, off = calculate_invoice_discount(D("4550"), D(percent))
        assert due == due.to_integral_value() and due + off == D("4550")
    rules = CancelRules(free_hours=48, late_fee_days=D("0.5"), no_show_percent=33)
    booking = SimpleNamespace(currency_code="KES", daily_rate=D("4555"), total_amount=D("13665"), billable_days=3,
                              pickup_at=PICKUP, start_date=PICKUP, end_date=RETURN, scheduled_return_at=RETURN)
    for reason, now in ((CancellationReason.client_cancelled, PICKUP - timedelta(hours=2)), (CancellationReason.no_show, PICKUP)):
        fee = suggest_fee(booking, reason, rules, D("13665"), now).fee
        assert fee > 0 and fee == fee.to_integral_value()
