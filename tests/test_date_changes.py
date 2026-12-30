"""Phase 6: changing a booking's dates keeps the money and the contract straight.

- Shorter: invoices are lowered (unpaid amounts first); overpaid money shows as
  owed back. Longer: money owed back pays for the added days first, then an open
  invoice grows, else an "extra days" invoice is made.
- A quotation that wasn't accepted yet takes the new price (no second invoice).
- A contract the client signed is kept as a version (old dates + signature) and
  goes back for signing as the next version; an unsigned one just redraws.
- The client portal can't reschedule a paid/signed booking, or onto a booked car.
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
NAIROBI = timezone(timedelta(hours=3))
# Pickup 10 days ahead at 10:00 Nairobi, 4 days → return 4 days later at 10:00.
PICKUP = (datetime.now(NAIROBI) + timedelta(days=10)).replace(hour=10, minute=0, second=0, microsecond=0)
RETURN = PICKUP + timedelta(days=4)


def _request() -> Request:
    # Own address: without Redis the limiter shares one 60/minute allowance per
    # address across every test, so these calls mustn't eat other tests' share.
    return Request({"type": "http", "method": "POST", "path": "/", "headers": [], "client": ("10.66.0.6", 1)})


def _user():
    from app.models.users import UserRole

    return SimpleNamespace(id=100, role=UserRole.tenant_admin, tenant_id=1, is_tenant_owner=True,
                           full_name="Mary Admin")


@pytest_asyncio.fixture
async def db():
    import app.models.airport_transfer  # noqa: F401  (Booking refers to it by name)

    tables = ["tenants", "users", "clients", "vehicles", "bookings", "invoices", "payments", "refunds",
              "activity_logs", "contracts", "contract_versions", "contract_originals", "tenant_profiles", "partner_time_off",
              "tenant_policies"]  # a signed contract sent back keeps its clause wording
    async with fresh_database(tables, autoflush=False) as (session, _engine):
        from sqlalchemy import text
        from app.models.bookings import Booking, BookingStatus
        from app.models.clients import Client, ClientStatus
        from app.models.contracts import Contract, ContractStatus
        from app.models.invoices import Invoice, InvoiceStatus
        from app.models.tenants import Tenant
        from app.models.users import User, UserRole
        from app.models.vehicles import Vehicle
        from app.services.pricing_selfdrive import quote_selfdrive

        session.add(Tenant(id=1, name="Agency 1", email="agency1@example.test"))
        await session.commit()
        session.add(User(id=100, tenant_id=1, full_name="Mary Admin", email="mary@example.test",
                         password_hash="x", role=UserRole.tenant_admin))
        session.add(Client(id=1, tenant_id=1, status=ClientStatus.active, first_name="Jane", last_name="W",
                           full_name="Jane W", phone="+254700000001", id_type="national_id", id_number="ID1"))
        session.add(Vehicle(id=1, tenant_id=1, make="Toyota", model="Axio", year=2018, plate_number="KAA 001A"))
        session.add(Vehicle(id=2, tenant_id=1, make="Mazda", model="Demio", year=2017, plate_number="KAB 002B"))
        session.add(Vehicle(id=3, tenant_id=1, make="Honda", model="Fit", year=2016, plate_number="KAC 003C"))
        session.add(Vehicle(id=4, tenant_id=1, make="Nissan", model="Note", year=2016, plate_number="KAD 004D"))
        await session.commit()

        q = quote_selfdrive(pickup_at=PICKUP, return_at=RETURN, daily_rate=Decimal("3000"))
        assert q.billable_days == 4 and q.total == 12000

        def booking(bid, vehicle=1, status=BookingStatus.confirmed):
            return Booking(id=bid, booking_number=f"B{bid}", tenant_id=1, client_id=1, vehicle_id=vehicle,
                           status=status, service_type="selfdrive", start_date=PICKUP, pickup_at=PICKUP,
                           end_date=RETURN, scheduled_return_at=RETURN, daily_rate=Decimal("3000"),
                           billable_days=4, computed_total=q.total, total_amount=q.total)

        # 1 paid in full · 2 paid 5,000 · 3 paid 10,000 · 4 quotation only (car 2) · 5 paid, signed (car 2, later dates)
        session.add_all([booking(1), booking(2, vehicle=3), booking(3, vehicle=4), booking(4, vehicle=2)])
        await session.commit()
        b5 = booking(5, vehicle=2)
        b5.pickup_at = b5.start_date = PICKUP + timedelta(days=20)
        b5.scheduled_return_at = b5.end_date = RETURN + timedelta(days=20)
        session.add(b5)
        await session.commit()

        def inv(iid, bid, paid, status, doc="invoice"):
            return Invoice(id=iid, tenant_id=1, booking_id=bid, invoice_number=f"INV{iid}", status=status,
                           doc_type=doc, amount_due=Decimal("12000"), amount_paid=Decimal(paid),
                           due_date=RETURN, share_token=f"tok-{iid}")

        session.add_all([
            inv(1, 1, 12000, InvoiceStatus.paid),
            inv(2, 2, 5000, InvoiceStatus.partially_paid),
            inv(3, 3, 10000, InvoiceStatus.partially_paid),
            inv(4, 4, 0, InvoiceStatus.sent, doc="quotation"),
            inv(5, 5, 12000, InvoiceStatus.paid),
            Contract(id=1, tenant_id=1, booking_id=1, contract_number="C1", status=ContractStatus.sent,
                     share_token="ctok-1", pdf_path="storage/contracts/C1.pdf"),
            Contract(id=5, tenant_id=1, booking_id=5, contract_number="C5", status=ContractStatus.signed,
                     signed_by_client=True, client_signed_at=PICKUP - timedelta(days=1),
                     signature_image_path="https://example.test/sig5.png", share_token="ctok-5",
                     share_token_expires_at=datetime.now(timezone.utc) + timedelta(days=5),
                     handover_signed_at=PICKUP - timedelta(days=1), handover_checklist={"Jack": True}),
        ])
        await session.commit()
        for table in ("invoices", "contracts", "contract_versions", "refunds"):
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


async def _change(db, bid, *, ret=None, pickup=None, note=None, refund=None):
    from app.models.bookings import Booking
    from app.services.booking_factory import apply_change

    b = await _get(db, Booking, bid)
    return await apply_change(db, b, user=_user(), new_return_raw=ret.isoformat() if ret else None,
                              new_pickup_raw=pickup.isoformat() if pickup else None, note=note,
                              refund=None if refund is None else Decimal(refund))


async def test_shorter_paid_booking_owes_money_back(db):
    from sqlalchemy import select
    from app.models.activity_log import ActivityLog
    from app.models.invoices import Invoice, InvoiceStatus

    out = await _change(db, 1, ret=RETURN - timedelta(days=1), note="Flight moved", refund=3000)
    assert out["kind"] == "reduce" and out["delta_amount"] == -3000
    i = await _get(db, Invoice, 1)
    assert (i.amount_due, i.amount_paid, i.status) == (Decimal("9000.00"), Decimal("12000.00"), InvoiceStatus.paid)
    m = await _money(db, 1)
    assert (m.charged, m.refund_owed, m.client_owes) == (9000, 3000, 0)
    log = (await db.execute(select(ActivityLog).where(ActivityLog.action == "booking_reduce"))).scalars().one()
    h = log.summary["headline"]
    assert h.startswith("Return moved from") and "Price down KES 3,000 to KES 9,000" in h
    assert "KES 3,000 to pay back to the client" in h and log.summary["note"] == "Flight moved"
    assert log.label == "Dates Changed"


async def test_shorter_paid_booking_needs_a_refund_choice(db):
    from sqlalchemy import select
    from app.core.errors import ValidationFailedError
    from app.models.activity_log import ActivityLog
    from app.models.refunds import Refund

    with pytest.raises(ValidationFailedError) as e:
        await _change(db, 1, ret=RETURN - timedelta(days=1))
    assert e.value.detail["title"] == "Choose a Refund"
    await db.rollback()
    with pytest.raises(ValidationFailedError) as e:
        await _change(db, 1, ret=RETURN - timedelta(days=1), refund=3001)
    assert e.value.detail["title"] == "Refund Out of Range"
    await db.rollback()
    # No refund: the whole overpayment is kept, recorded with the reason.
    await _change(db, 1, ret=RETURN - timedelta(days=1), refund=0, note="Late notice")
    m = await _money(db, 1)
    assert (m.charged, m.kept_no_refund, m.refund_owed, m.client_owes) == (9000, 3000, 0, 0)
    row = (await db.execute(select(Refund))).scalars().one()
    assert (row.kind.value, row.amount, row.method, row.reason) == ("kept", Decimal("3000.00"), None, "Late notice")
    log = (await db.execute(select(ActivityLog).where(ActivityLog.action == "booking_reduce"))).scalars().one()
    assert "KES 3,000 kept, no refund" in log.summary["headline"]


async def test_shorter_paid_booking_custom_refund(db):
    await _change(db, 1, ret=RETURN - timedelta(days=1), refund=1000)
    m = await _money(db, 1)
    assert (m.kept_no_refund, m.refund_owed) == (2000, 1000)


async def test_shorter_part_paid_lowers_unpaid_first(db):
    from app.models.invoices import Invoice, InvoiceStatus

    await _change(db, 2, ret=RETURN - timedelta(days=2))          # −6,000; 7,000 was unpaid
    i = await _get(db, Invoice, 2)
    assert (i.amount_due, i.status) == (Decimal("6000.00"), InvoiceStatus.partially_paid)
    m = await _money(db, 2)
    assert (m.client_owes, m.refund_owed) == (1000, 0)


async def test_shorter_below_what_was_paid_no_longer_blocked(db):
    from app.models.invoices import Invoice, InvoiceStatus

    await _change(db, 3, ret=RETURN - timedelta(days=2), refund=4000)  # −6,000; only 2,000 unpaid
    i = await _get(db, Invoice, 3)
    assert (i.amount_due, i.amount_paid, i.status) == (Decimal("6000.00"), Decimal("10000.00"), InvoiceStatus.paid)
    assert (await _money(db, 3)).refund_owed == 4000


async def test_longer_uses_money_owed_back_first(db):
    from sqlalchemy import func, select
    from app.models.invoices import Invoice

    await _change(db, 1, ret=RETURN - timedelta(days=1), refund=3000)  # owe back 3,000
    await _change(db, 1, ret=RETURN)                              # +3,000 paid from it
    assert (await _get(db, Invoice, 1)).amount_due == Decimal("12000.00")
    m = await _money(db, 1)
    assert (m.charged, m.refund_owed, m.client_owes) == (12000, 0, 0)
    n = (await db.execute(select(func.count(Invoice.id)).where(Invoice.booking_id == 1))).scalar_one()
    assert n == 1                                                  # no extra invoice


async def test_longer_after_refund_paid_makes_extra_days_invoice(db):
    from sqlalchemy import select
    from app.models.invoices import Invoice
    from app.models.payments import PaymentMethod
    from app.models.refunds import Refund, RefundStatus

    await _change(db, 1, ret=RETURN - timedelta(days=1), refund=3000)
    db.add(Refund(tenant_id=1, booking_id=1, amount=Decimal("3000"), method=PaymentMethod.manual,
                  status=RefundStatus.completed, paid_at=datetime.now(timezone.utc), recorded_by=100))
    await db.commit()
    assert (await _money(db, 1)).refund_owed == 0
    await _change(db, 1, ret=RETURN)
    extra = (await db.execute(select(Invoice).where(Invoice.booking_id == 1, Invoice.invoice_kind == "extension"))
             ).scalars().one()
    assert extra.amount_due == Decimal("3000.00")
    assert (await _money(db, 1)).client_owes == 3000


async def test_quotation_takes_the_new_price(db):
    from sqlalchemy import select
    from app.models.invoices import Invoice

    await _change(db, 4, ret=RETURN + timedelta(days=1))
    docs = (await db.execute(select(Invoice).where(Invoice.booking_id == 4))).scalars().all()
    assert [(d.doc_type, d.amount_due) for d in docs] == [("quotation", Decimal("15000.00"))]


async def test_signed_contract_kept_and_sent_for_signing_again(db):
    from sqlalchemy import select
    from app.models.contract_versions import ContractVersion
    from app.models.contracts import Contract, ContractStatus

    await _change(db, 5, ret=RETURN + timedelta(days=19), refund=3000)         # one day shorter
    v = (await db.execute(select(ContractVersion))).scalars().one()
    assert (v.version, v.billable_days, v.total_amount) == (1, 4, Decimal("12000.00"))
    assert v.return_at == RETURN + timedelta(days=20) and v.signature_image_path.endswith("sig5.png")
    assert "Return moved from" in v.reason and v.replaced_by == 100
    c = await _get(db, Contract, 5)
    assert (c.version, c.signed_by_client, c.status, c.signature_image_path) == (2, False, ContractStatus.sent, None)
    assert c.share_token == "ctok-5"                               # same link
    assert c.handover_signed_at is not None and c.handover_checklist == {"Jack": True}

    # unsigned contract: no version, its saved PDF is dropped so it redraws
    await _change(db, 1, ret=RETURN - timedelta(days=1), refund=3000)
    c1 = await _get(db, Contract, 1)
    assert (c1.version, c1.pdf_path) == (1, None)
    assert len((await db.execute(select(ContractVersion))).scalars().all()) == 1


async def test_preview_shows_money_and_contract(db):
    from app.models.bookings import Booking
    from app.services.booking_factory import quote_change

    q = await quote_change(db, await _get(db, Booking, 5), new_return_raw=(RETURN + timedelta(days=18)).isoformat())
    assert q["delta_amount"] == -6000 and q["contract"] == "resign"
    assert (q["money"]["refund_owed"], q["money"]["client_owes"], q["money"]["charged_after"]) == (6000, 0, 6000)
    q = await quote_change(db, await _get(db, Booking, 2), new_return_raw=(RETURN + timedelta(days=1)).isoformat())
    assert q["contract"] is None and q["money"]["client_owes"] == 10000


async def test_old_version_pdf_draws_the_signed_dates(db, monkeypatch):
    from app.models.bookings import Booking
    from app.models.contracts import Contract
    from app.services import contract_pdf
    from app.services.contract_versions import render_version_pdf

    await _change(db, 5, ret=RETURN + timedelta(days=19), refund=3000)
    seen = {}

    async def fake_pdf(contract, session):
        b = contract.booking
        seen.update(end=b.end_date, days=b.billable_days, total=b.total_amount,
                    signed=contract.signed_by_client, sig=contract.signature_image_path)
        return b"%PDF-fake"

    monkeypatch.setattr(contract_pdf, "generate_contract_pdf", fake_pdf)
    assert await render_version_pdf(db, 5, 1, 1) == b"%PDF-fake"
    assert seen == {"end": RETURN + timedelta(days=20), "days": 4, "total": Decimal("12000.00"),
                    "signed": True, "sig": "https://example.test/sig5.png"}
    # nothing was saved
    b = await _get(db, Booking, 5)
    assert (b.billable_days, b.total_amount) == (3, Decimal("9000.00"))
    assert (await _get(db, Contract, 5)).signed_by_client is False


async def test_client_portal_reschedule_guards(db):
    from app.core.errors import AppException
    from app.routers.invoice.public import ReschedulePayload, reschedule_booking_public

    later = ReschedulePayload(pickup_at=PICKUP + timedelta(days=1), scheduled_return_at=RETURN + timedelta(days=1))
    with pytest.raises(AppException) as paid:
        await reschedule_booking_public(_request(), "tok-1", later, db=db)       # booking 1 is paid
    assert paid.value.detail["title"] == "Contact the Agency"
    await db.rollback()
    clash = ReschedulePayload(pickup_at=PICKUP + timedelta(days=19), scheduled_return_at=RETURN + timedelta(days=19))
    with pytest.raises(AppException) as busy:
        await reschedule_booking_public(_request(), "tok-4", clash, db=db)       # car 2 is booked by 5 then
    assert busy.value.detail["title"] == "Vehicle Already Booked"
