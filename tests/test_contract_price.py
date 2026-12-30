"""The contract's price is what the client is charged, and a signed contract
always reads as it was signed; changes only show in a new version (2026-12-29).

Needs a THROWAWAY Postgres: see tests/_realdb.py.
"""
import base64
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
from types import SimpleNamespace

import pytest
import pytest_asyncio
from fastapi import Request

from _realdb import fresh_database, requires_test_db

pytestmark = [pytest.mark.asyncio, requires_test_db]
NAIROBI = timezone(timedelta(hours=3))
PICKUP = (datetime.now(NAIROBI) + timedelta(days=10)).replace(hour=10, minute=0, second=0, microsecond=0)
RETURN = PICKUP + timedelta(days=3)


def _request():
    return Request({"type": "http", "method": "POST", "path": "/", "headers": [], "client": ("10.66.0.29", 1)})


def _user():
    from app.models.users import UserRole

    return SimpleNamespace(id=100, role=UserRole.tenant_admin, tenant_id=1, is_tenant_owner=True, full_name="Mary")


@pytest_asyncio.fixture
async def db(monkeypatch):
    import app.models.airport_transfer  # noqa: F401

    from app.routers.contract import public

    async def saved(**_kw):
        return "https://example.test/sig.png"

    monkeypatch.setattr(public, "upload_file", saved)
    tables = ["tenants", "users", "clients", "vehicles", "drivers", "bookings", "invoices", "payments", "refunds",
              "activity_logs", "contracts", "contract_versions", "contract_originals", "tenant_profiles", "partner_time_off",
              "tenant_policies", "notifications"]
    async with fresh_database(tables, autoflush=False) as (session, _engine):
        from sqlalchemy import text
        from app.models.bookings import Booking, BookingStatus
        from app.models.clients import Client, ClientStatus
        from app.models.contracts import Contract, ContractStatus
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
                            daily_rate=D("5000"), features=["Jack"]))
        session.add(Vehicle(id=2, tenant_id=1, make="Mazda", model="Demio", year=2017, plate_number="KAB 002B",
                            daily_rate=D("5000"), features=["Spare tyre", "Radio"]))
        await session.commit()
        # 3 days × 5,000 + 2,000 delivery, 5,000 deposit
        session.add(Booking(id=1, booking_number="B1", tenant_id=1, client_id=1, vehicle_id=1,
                            status=BookingStatus.confirmed, service_type="selfdrive", start_date=PICKUP,
                            pickup_at=PICKUP, end_date=RETURN, scheduled_return_at=RETURN, daily_rate=D("5000"),
                            billable_days=3, computed_total=D("17000"), total_amount=D("17000"),
                            delivery_fee=D("2000"), deposit_amount=D("5000")))
        await session.commit()
        session.add(Contract(id=1, tenant_id=1, booking_id=1, contract_number="C1", status=ContractStatus.sent,
                             share_token="ctok", handover_items=["Jack"], handover_checklist={"Jack": True},
                             handover_signed_at=datetime.now(timezone.utc),
                             handover_signature_image_path="https://example.test/h1.png"))
        await session.commit()
        for table in ("invoices", "contracts", "contract_versions"):
            await session.execute(text(f"SELECT setval('{table}_id_seq', 100)"))
        await session.commit()
        yield session


async def _load(db):
    from app.models.bookings import Booking
    from app.models.contracts import Contract

    db.expire_all()
    return await db.get(Contract, 1), await db.get(Booking, 1)


async def _shown(db):
    from app.services import contract_price

    return await contract_price.shown(db, *(await _load(db)))


async def _discount(db, total, reason=None):
    from app.services.invoices import create_invoice_for_booking

    _c, booking = await _load(db)
    return await create_invoice_for_booking(booking, db, adjusted_total=D(total), discount_reason=reason, user_id=100)


async def _sign(db):
    from app.routers.contract.public import sign_contract_public
    from app.schemas.contract import ContractSignPayload

    png = "data:image/png;base64," + base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"x" * 200).decode()
    await sign_contract_public(_request(), "ctok", ContractSignPayload(signature=png), db=db)


async def _public(db):
    from app.routers.contract.public import view_contract_public

    db.expire_all()
    return await view_contract_public(_request(), "ctok", db=db)


async def _versions(db):
    from app.services.contract_versions import versions_for

    contract, _b = await _load(db)
    return await versions_for(db, contract)


# The print settings of the last _pdf (the Premium contract adds a footer on every page).
PRINTED: dict = {}


async def _pdf(db, monkeypatch, version=None):
    """The page the PDF is printed from (contract as it is, or an earlier version)."""
    from app.services import contract_pdf
    from app.services.contract_versions import render_version_pdf

    seen = {}

    class Page:
        async def setContent(self, html):
            seen["html"] = html

        async def evaluate(self, *_a):  # the Premium contract waits for its fonts
            return True

        async def pdf(self, **kw):
            PRINTED.clear()
            PRINTED.update(kw)
            return b"%PDF"

        async def close(self):
            pass

    async def browser():
        async def new_page():
            return Page()
        return SimpleNamespace(newPage=new_page)

    async def no_image(*_a, **_kw):
        return None

    monkeypatch.setattr(contract_pdf.browser_pool, "get_browser", browser)
    monkeypatch.setattr(contract_pdf, "resolve_signature_data_uri", no_image)
    contract, _b = await _load(db)
    if version:
        assert await render_version_pdf(db, 1, 1, version) == b"%PDF"
    else:
        await contract_pdf.generate_contract_pdf(contract, db)
    return " ".join(seen["html"].split())


def _adds_up(price):
    assert sum(D(x["amount"]) for x in price["lines"]) - D(price["discount"]) == D(price["total"])


async def test_no_invoice_yet_shows_the_booking_price(db):
    price = (await _shown(db))["price"]
    assert [(x["label"], x["amount"]) for x in price["lines"]] == [
        ("Vehicle rental", "15000.00"), ("Delivery", "2000.00")]
    assert price["total"] == "17000.00" and price["deposit"] == "5000.00"
    _adds_up(price)


async def test_discount_shows_on_page_and_pdf(db, monkeypatch):
    await _discount(db, "16000", "Returning client")
    page = await _public(db)
    assert page.total_amount == "16000.00" and page.price.discount == "1000.00"
    assert page.price.lines[0].detail == "3 days × 5,000"
    _adds_up(page.price.model_dump())
    html = await _pdf(db, monkeypatch)
    for text in ("15,000.00", "Delivery", "-1,000.00", "Returning client", "KES 16,000.00", "5,000.00"):
        assert text in html


async def test_deposit_and_extra_charges_are_not_in_the_total(db):
    from app.models.invoices import Invoice, InvoiceStatus

    await _discount(db, "17000")
    db.add(Invoice(tenant_id=1, booking_id=1, invoice_number="X1", status=InvoiceStatus.sent, invoice_kind="extras",
                   amount_due=D("900"), due_date=RETURN))
    await db.commit()
    assert (await _shown(db))["price"]["total"] == "17000.00"


async def test_signed_contract_never_changes(db, monkeypatch):
    from app.models.clients import Client
    from app.models.vehicles import Vehicle

    await _discount(db, "16000")
    await _sign(db)
    _c, booking = await _load(db)
    booking.vehicle_id, booking.total_amount, booking.daily_rate = 2, D("99000"), D("9000")
    booking.pickup_at = PICKUP + timedelta(days=1)
    (await db.get(Client, 1)).full_name = "Someone Else"
    (await db.get(Vehicle, 1)).daily_rate = D("8000")
    await db.commit()
    page = await _public(db)
    assert (page.client_name, page.vehicle_plate, page.total_amount) == ("Jane W", "KAA 001A", "16000.00")
    assert datetime.fromisoformat(page.start_date) == PICKUP
    html = await _pdf(db, monkeypatch)
    assert "KAA 001A" in html and "KES 16,000.00" in html and "Someone Else" not in html
    assert await _versions(db) == []


async def test_price_change_after_signing_makes_a_new_version(db, monkeypatch):
    await _sign(db)
    await _discount(db, "15000")
    contract, _b = await _load(db)
    assert (contract.version, contract.signed_by_client, contract.share_token) == (2, False, "ctok")
    kept = (await _versions(db))[0]
    assert kept.total_amount == D("17000") and "17,000 to KES 15,000" in kept.reason
    assert (await _public(db)).total_amount == "15000.00"
    old = await _pdf(db, monkeypatch, version=1)
    assert "KES 17,000.00" in old and "Discount" not in old
    new = await _pdf(db, monkeypatch)
    assert "KES 15,000.00" in new and "Version 2" in new


async def test_invoice_edit_after_signing_makes_a_new_version(db):
    from app.routers.invoice.admin import update_invoice
    from app.schemas.invoice import InvoiceUpdate

    invoice_id = (await _discount(db, "17000")).id
    await _sign(db)
    await update_invoice(_request(), invoice_id, InvoiceUpdate(notes="Hello"), db=db, current_user=_user())
    assert await _versions(db) == []                       # not a price change
    await update_invoice(_request(), invoice_id, InvoiceUpdate(discount_percent=D("10")), db=db, current_user=_user())
    assert [v.total_amount for v in await _versions(db)] == [D("17000")]
    assert (await _shown(db))["price"]["total"] == "15300.00"


@pytest.mark.parametrize("paid", [False, True])
async def test_extending_a_signed_booking(db, monkeypatch, paid):
    from app.models.invoices import InvoiceStatus
    from app.services.booking_factory import apply_change

    invoice = await _discount(db, "16000")
    if paid:                                               # the added days go on their own invoice
        invoice.amount_paid, invoice.status = D("16000"), InvoiceStatus.paid
        await db.commit()
    await _sign(db)
    _c, booking = await _load(db)
    await apply_change(db, booking, user=_user(), new_return_raw=(RETURN + timedelta(days=2)).isoformat())
    now = (await _shown(db))["price"]
    assert now["lines"][0]["detail"] == "5 days × 5,000"
    _adds_up(now)
    from app.services.booking_money import booking_money

    _c, booking = await _load(db)
    assert D(now["total"]) == (await booking_money(db, booking)).rent       # exactly what is charged
    # Two more days only; the delivery already charged stays in the total, once.
    assert now["total"] == "26000.00" and booking.total_amount == D("27000")
    assert [(x["label"], x["amount"]) for x in now["lines"]] == [
        ("Vehicle rental", "25000.00"), ("Delivery", "2000.00")]
    old = await _pdf(db, monkeypatch, version=1)
    assert "3 days × 5,000" in old and "KES 16,000.00" in old and "-1,000.00" in old


async def test_regenerating_a_signed_contract(db, monkeypatch):
    from app.core.errors import AppException
    from app.services.contracts import regenerate_contract_for_booking

    await _sign(db)
    with pytest.raises(AppException) as same:
        await regenerate_contract_for_booking(1, 1, db, user_id=100)
    assert same.value.detail["title"] == "Nothing Has Changed"
    await db.rollback()

    _c, booking = await _load(db)
    booking.vehicle_id = 2
    booking.destination = "Naivasha"
    await db.commit()
    contract = await regenerate_contract_for_booking(1, 1, db, user_id=100)
    assert (contract.version, contract.signed_by_client) == (2, False)
    # another car: its own checklist
    assert contract.handover_items == ["Spare tyre", "Radio"] and contract.handover_signed_at is None
    assert (await _public(db)).vehicle_plate == "KAB 002B"
    # Regenerating the unsigned version keeps the signed one.
    await regenerate_contract_for_booking(1, 1, db, user_id=100)
    assert [v.version for v in await _versions(db)] == [1]
    old = await _pdf(db, monkeypatch, version=1)
    assert "KAA 001A" in old and "Jack" in old and "Spare tyre" not in old and "Naivasha" not in old
    contract, _b = await _load(db)
    assert contract.version == 2 and contract.handover_signed_at is None      # drawing it saved nothing


async def test_contract_signed_before_prices_were_kept(db, monkeypatch):
    from app.models.contracts import ContractStatus

    contract, _b = await _load(db)
    contract.signed_by_client, contract.status = True, ContractStatus.signed
    contract.client_signed_at = datetime.now(timezone.utc)
    await db.commit()
    assert (await _shown(db))["price"]["total"] == "17000.00"
    await _discount(db, "12000")
    assert "KES 17,000.00" in await _pdf(db, monkeypatch, version=1)          # the price before the change


async def test_older_kept_version_uses_its_own_total(db, monkeypatch):
    from app.models.contract_versions import ContractVersion

    await _discount(db, "11000")
    db.add(ContractVersion(tenant_id=1, contract_id=1, booking_id=1, version=1, pickup_at=PICKUP,
                           return_at=RETURN - timedelta(days=1), billable_days=2, daily_rate=D("5000"),
                           total_amount=D("12000"), currency_code="KES", client_signed_at=PICKUP))
    await db.commit()
    html = await _pdf(db, monkeypatch, version=1)
    assert "KES 12,000.00" in html and "2 days × 5,000" in html
    assert "security deposit of KES 5,000" in html


async def test_finished_booking_gets_no_new_version(db):
    from app.models.bookings import BookingStatus

    await _sign(db)
    _c, booking = await _load(db)
    booking.status = BookingStatus.completed
    await db.commit()
    await _discount(db, "15000")
    assert await _versions(db) == []
    assert (await _shown(db))["price"]["total"] == "17000.00"


async def test_dates_changed_twice_keep_the_delivery_once(db):
    from app.services.booking_factory import apply_change, quote_change

    for days, total in ((2, "27000"), (-1, "12000")):
        _c, booking = await _load(db)
        new = (RETURN + timedelta(days=days)).isoformat()
        quote = await quote_change(db, booking, new_return_raw=new)
        assert quote["new"]["total"] == D(total) == sum(D(str(x["amount"])) for x in quote["new"]["lines"])
        await apply_change(db, booking, user=_user(), new_return_raw=new)
        _c, booking = await _load(db)
        assert booking.total_amount == booking.computed_total == D(total)


async def test_client_reschedule_keeps_the_delivery(db):
    from app.models.invoices import Invoice, InvoiceStatus
    from app.routers.invoice.public import ReschedulePayload, reschedule_booking_public

    db.add(Invoice(id=1, tenant_id=1, booking_id=1, invoice_number="Q1", status=InvoiceStatus.sent,
                   doc_type="quotation", amount_due=D("17000"), due_date=PICKUP, share_token="qtok"))
    await db.commit()
    try:
        await reschedule_booking_public(
            _request(), "qtok", ReschedulePayload(pickup_at=PICKUP, scheduled_return_at=RETURN + timedelta(days=1)), db=db)
    except Exception as e:           # the reply page needs tables this test doesn't build; the change is saved first
        if "does not exist" not in str(e):
            raise
        await db.rollback()
    _c, booking = await _load(db)
    assert booking.total_amount == D("22000")
    assert (await db.get(Invoice, 1)).amount_due == D("22000")
