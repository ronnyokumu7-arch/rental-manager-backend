"""Corporate clients, step 2 part A (user decisions 2027-01-02): a company pays for its staff's
trip. The bill, receipts, money owed and refunds are the company's; the driver sees no money;
private trips never reach the company. Needs a THROWAWAY Postgres: see tests/_realdb.py.
"""
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
from types import SimpleNamespace

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI
from sqlalchemy import select

from _realdb import fresh_database, requires_test_db

pytestmark = [pytest.mark.asyncio, requires_test_db]

START = (datetime.now(timezone.utc) + timedelta(days=10)).replace(microsecond=0)
COMPANY, JANE, PETER, STRANGER = 1, 1, 2, 3


async def _nothing(*_a, **_k):
    return None


@pytest_asyncio.fixture
async def w(monkeypatch):
    """Acme (approved) pays; Jane and Peter drive for it, client 3 doesn't."""
    import app.models.airport_transfer  # noqa: F401
    from app.companies import router as companies, terms_router
    from app.core import limiter as _limiter  # noqa: F401
    from app.db.database import get_db
    from app.dependencies.auth import get_current_client, get_current_user
    from app.dependencies.commission_lock import require_not_commission_locked
    from app.dependencies.subscription import require_active_subscription
    from app.dependencies.tenant import TenantScope, get_tenant_scope
    from app.routers import check, client_portal, refunds
    from app.routers.booking import management_create
    from app.routers.client import summary
    from app.routers.contract import public as contract_public
    from app.routers.invoice import admin as invoice_admin
    from app.routers.invoice import public as invoice_public
    from app.services import booking_factory

    # No cache server and no PDF drawing in these tests.
    for module in (booking_factory, contract_public, invoice_admin, invoice_public):
        for name in [n for n in dir(module) if n.startswith(("invalidate_", "get_cached_", "set_cached_"))]:
            monkeypatch.setattr(module, name, _nothing)
    monkeypatch.setattr(management_create, "render_and_store_contract_pdf", _nothing)

    tables = ["tenants", "users", "clients", "client_invites", "drivers", "document_registry", "quotations", "tasks",
              "tenant_profiles", "tenant_policies", "vehicles", "activity_logs", "companies", "company_contacts",
              "company_documents", "company_members", "company_terms", "bookings", "invoices", "payments", "refunds", "contracts",
              "contract_versions", "contract_originals", "receipt_originals", "booking_charges", "mpesa_configs",
              "bank_account_configs", "airtel_money_configs", "notifications",
              "partners", "partner_trips", "partner_vehicle_assignments", "partner_time_off", "commission_events",
              "platform_settings", "subscriptions"]
    from app.db.database import Base
    tables = [t for t in tables if t in Base.metadata.tables]
    async with fresh_database(tables, autoflush=False) as (db, _engine):
        from app.companies.models import Company, CompanyContact, CompanyMember
        from app.models.clients import Client, ClientStatus
        from app.models.tenants import Tenant
        from app.models.users import User, UserRole
        from app.models.vehicles import Vehicle, VehicleStatus

        for i in (1, 2):
            db.add(Tenant(id=i, name=f"Agency {i}", email=f"agency{i}@example.test"))
        await db.commit()
        db.add(User(id=100, tenant_id=1, full_name="Admin", email="a@example.test", password_hash="x",
                    role=UserRole.tenant_admin))
        db.add(User(id=200, tenant_id=2, full_name="Other", email="o@example.test", password_hash="x",
                    role=UserRole.tenant_admin))
        for cid, first in ((1, "Jane"), (2, "Peter"), (3, "Mary")):
            db.add(Client(id=cid, tenant_id=1, status=ClientStatus.active, first_name=first, last_name="Otieno",
                          full_name=f"{first} Otieno", phone=f"+25470000000{cid}", id_type="national_id",
                          id_number=f"ID{cid}", tax_pin=f"A00000000{cid}Z", email=f"{first.lower()}@acmedrivers.co.ke"))
        for vid in (1, 2, 3):
            db.add(Vehicle(id=vid, tenant_id=1, make="Toyota", model="Prado", plate_number=f"KDA 00{vid}A", year=2020,
                           daily_rate=D("5000"), deposit_amount=D("10000"), status=VehicleStatus.available))
        db.add(Company(id=1, tenant_id=1, name="Acme Logistics Ltd", company_type="limited", tax_id="P051234567X",
                       status="approved", email="info@acme.co.ke", phone="+254722000111",
                       contacts=[CompanyContact(tenant_id=1, role="admin", full_name="Grace Njeri",
                                                phone="+254712345678", email="grace@acme.co.ke")]))
        db.add(Company(id=2, tenant_id=1, name="Beta Ltd", status="pending"))
        db.add(Company(id=3, tenant_id=2, name="Gamma Ltd", status="approved"))
        await db.commit()
        for cid in (1, 2):
            db.add(CompanyMember(tenant_id=1, company_id=1, client_id=cid))
        await db.commit()

        who = SimpleNamespace(user=SimpleNamespace(id=100, tenant_id=1, role=UserRole.tenant_admin, full_name="Admin",
                                                   is_tenant_owner=True), client=None)

        async def user():
            return who.user

        async def portal_client():
            return await db.get(Client, who.client)

        async def scope():
            return TenantScope(tenant_id=who.user.tenant_id, is_super_admin=False) \
                if "is_super_admin" in TenantScope.__init__.__code__.co_varnames else SimpleNamespace(tenant_id=who.user.tenant_id)

        async def session():
            try:
                yield db
            except Exception:
                await db.rollback()
                raise

        app = FastAPI()
        app.include_router(companies.router)
        app.include_router(terms_router.router)
        app.include_router(management_create.router, prefix="/bookings")
        app.include_router(client_portal.router)
        app.include_router(summary.router, prefix="/clients")
        app.include_router(refunds.router)
        app.include_router(invoice_admin.router, prefix="/invoices")
        app.include_router(invoice_public.router, prefix="/invoices")
        app.include_router(contract_public.router, prefix="/contracts")
        app.include_router(check.router)
        app.dependency_overrides = {
            get_current_user: user, require_active_subscription: user, require_not_commission_locked: user,
            get_current_client: portal_client, get_tenant_scope: scope, get_db: session}
        from app.main import app as real
        app.exception_handlers.update(real.exception_handlers)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as http:
            async def call(method, path, **kw):
                r = await http.request(method, path, **kw)
                return SimpleNamespace(code=r.status_code, body=r.json() if r.content else None)
            call.db, call.who = db, who
            yield call


async def _book(w, client=JANE, company=COMPANY, car=1, days=2, start=START, **extra):
    body = {"client_id": client, "vehicle_id": car, "pickup_at": start.isoformat(),
            "scheduled_return_at": (start + timedelta(days=days)).isoformat(), **extra}
    if company:
        body["company_id"] = company
    return await w("POST", "/bookings/", json=body)


async def _invoice(w, booking_id, kind="booking"):
    from app.models.invoices import Invoice
    return (await w.db.execute(select(Invoice).where(
        Invoice.booking_id == booking_id, Invoice.invoice_kind == kind))).scalars().first()


async def _share(w, booking_id):
    from app.models.contracts import Contract
    from app.models.invoices import InvoiceStatus
    inv = await _invoice(w, booking_id)
    inv.share_token, inv.status = f"inv-{booking_id}", InvoiceStatus.sent
    c = (await w.db.execute(select(Contract).where(Contract.booking_id == booking_id))).scalars().first()
    c.share_token = f"con-{booking_id}"
    await w.db.commit()
    return inv, c


async def test_the_booking_keeps_the_driver_and_the_company_that_pays(w):
    r = await _book(w, company_order_number="  LPO  77 ")
    assert r.code == 201, r.body
    assert (r.body["client_id"], r.body["company_id"], r.body["company_name"]) == (JANE, COMPANY, "Acme Logistics Ltd")
    assert r.body["company_order_number"] == "LPO 77"
    assert r.body["company_approved_by"] == "Grace Njeri"          # the company's admin, unless named
    assert D(r.body["total_amount"]) == D("10000")                  # same price as anyone
    r = await _book(w, car=2, company_approved_by="Tom Mboya")
    assert r.body["company_approved_by"] == "Tom Mboya" and r.body["company_order_number"] is None


async def test_a_private_booking_is_unchanged(w):
    r = await _book(w, company=None, company_order_number="77")
    assert r.code == 201 and r.body["company_id"] is None and r.body["company_order_number"] is None


async def test_only_an_approved_company_and_its_current_staff(w):
    from app.companies.models import Company, CompanyMember
    r = await _book(w, company=2)
    assert r.code == 400 and "not approved yet" in str(r.body)
    assert (await _book(w, company=3)).code == 404                  # another agency's company
    r = await _book(w, client=STRANGER)
    assert r.code == 409 and "doesn't drive for Acme" in str(r.body)
    m = (await w.db.execute(select(CompanyMember).where(CompanyMember.client_id == JANE))).scalars().one()
    m.left_at = datetime.now(timezone.utc)
    await w.db.commit()
    assert (await _book(w)).code == 409                             # left the company
    (await w.db.get(Company, 1)).status = "suspended"
    await w.db.commit()
    assert (await _book(w, client=PETER)).code == 400


async def test_invoices_name_the_company_and_lists_link_to_it(w):
    b = (await _book(w, company_order_number="LPO 9")).body
    row = next(i for i in (await w("GET", "/invoices/")).body["items"] if i["booking_id"] == b["id"])
    assert (row["client_name"], row["client_id"], row["company_id"]) == ("Acme Logistics Ltd", None, 1)
    assert row["client_phone"] == "+254712345678" and row["traveller_name"] == "Jane Otieno"

    from app.services import invoice_pdf
    ctx = await invoice_pdf._context(await _invoice(w, b["id"]), w.db)
    assert ctx["client"] == {"name": "Acme Logistics Ltd", "pin": "P051234567X", "email": "grace@acme.co.ke",
                             "phone": "+254712345678", "order": "LPO 9"}
    assert (ctx["trip"]["traveller_label"], ctx["trip"]["traveller"]) == ("Driver", "Jane Otieno")
    html = invoice_pdf.render_invoice_html(ctx)
    assert "LPO LPO 9" not in html and "LPO 9" in html and "P051234567X" in html
    assert "A000000001Z" not in html and "+254700000001" not in html   # never the driver's own PIN or phone


async def test_the_company_page_bill_has_no_way_to_the_contract(w):
    b = (await _book(w)).body
    await _share(w, b["id"])
    r = await w("GET", f"/invoices/public/inv-{b['id']}")
    assert r.code == 200, r.body
    assert r.body["client_name"] == "Acme Logistics Ltd" and r.body["is_company"]
    assert r.body["traveller_name"] == "Jane Otieno" and r.body["contract_token"] is None
    assert D(str(r.body["amount_due"])) == D("10000")


async def test_the_driver_signs_without_prices_or_a_payment_link(w):
    b, private = (await _book(w)).body, (await _book(w, car=2, company=None)).body
    for x in (b, private):
        await _share(w, x["id"])
    r = await w("GET", f"/contracts/public/con-{b['id']}")
    assert r.code == 200, r.body
    assert r.body["paid_by"] == "Acme Logistics Ltd" and r.body["client_name"] == "Jane Otieno"
    for hidden in ("price", "total_amount", "invoice_token", "invoice_status", "invoice_amount_due", "invoice_amount_paid"):
        assert r.body[hidden] is None, hidden
    text = str(r.body)
    assert "10,000" not in text and "10000" not in text             # nor in a clause (the deposit)
    r = await w("GET", f"/contracts/public/con-{private['id']}")     # a private one is as before
    assert r.body["paid_by"] is None and r.body["invoice_token"] and r.body["total_amount"] == "10000.00"


@pytest.mark.parametrize("template", ["contract_formal.html", "contract_formal_2.html", "contract_premium.html"])
async def test_the_contract_paper_has_no_prices(w, monkeypatch, template):
    from app.models.contracts import Contract
    from app.services import contract_pdf, document_templates

    b = (await _book(w)).body
    pages = []

    class Page:
        async def setContent(self, html): pages.append(html)
        async def evaluate(self, _js): return True
        async def pdf(self, **_k): return b"%PDF"
        async def close(self): return None

    class Browser:
        async def newPage(self): return Page()

    async def browser(**_k): return Browser()
    monkeypatch.setattr(contract_pdf.browser_pool, "get_browser", browser)
    key = next(k for k in (*document_templates.FORMAL, document_templates.CLASSIC)
               if document_templates.contract_file(k) == template)

    async def chosen(*_a): return key
    monkeypatch.setattr(document_templates, "contract_template", chosen)
    c = (await w.db.execute(select(Contract).where(Contract.booking_id == b["id"]))).scalars().one()
    await contract_pdf.generate_contract_pdf(c, w.db)
    assert "Paid by Acme Logistics Ltd" in pages[0] and "Jane Otieno" in pages[0]
    assert "10,000" not in pages[0] and "5,000" not in pages[0]


async def test_the_portal_hides_money_on_company_trips_only(w):
    b, private = (await _book(w)).body, (await _book(w, car=2, company=None, delivery_fee=500)).body
    w.who.client = JANE
    rows = {r["id"]: r for r in (await w("GET", "/clients/me/bookings")).body["items"]}
    one = (await w("GET", f"/clients/me/bookings/{b['id']}")).body
    for r in (rows[b["id"]], one):
        assert r["paid_by"] == "Acme Logistics Ltd" and r["vehicle_name"] == "Toyota Prado"
        assert r["total_amount"] is None and r["daily_rate"] is None and r["amount_charged"] is None
        assert "000" not in str({k: v for k, v in r.items() if k not in ("created_at", "booking_number", "vehicle_plate")
                                 and "date" not in k and "_at" not in k})
    assert rows[private["id"]]["paid_by"] is None and D(rows[private["id"]]["total_amount"]) == D("10500")


async def _pay(w, booking_id, amount, kind="booking"):
    from app.models.invoices import InvoiceStatus
    from app.models.payments import Payment, PaymentMethod, PaymentStatus
    inv = await _invoice(w, booking_id, kind)
    inv.amount_paid = D(amount)
    inv.status = InvoiceStatus.paid if D(amount) >= inv.amount_due else InvoiceStatus.partially_paid
    p = Payment(tenant_id=1, invoice_id=inv.id, amount=D(amount), currency_code="KES", method=PaymentMethod.mpesa,
                reference=f"R{booking_id}", status=PaymentStatus.completed, paid_at=datetime.now(timezone.utc))
    w.db.add(p)
    await w.db.commit()
    return p


async def test_money_owed_is_the_companys_and_private_trips_stay_private(w):
    b, private = (await _book(w)).body, (await _book(w, car=2, company=None)).body
    for x in (b, private):
        await _share(w, x["id"])
    await _pay(w, b["id"], "4000")
    acct = (await w("GET", "/companies/1/account")).body
    assert [t["booking_id"] for t in acct["trips"]] == [b["id"]]     # never Jane's own trip
    assert acct["trips"][0]["driver_name"] == "Jane Otieno" and acct["trips"][0]["owed"] == 16000   # 6,000 + the deposit
    assert (acct["billed"], acct["deposits"], acct["paid"], acct["owed"], acct["trips_upcoming"]) == (20000, 10000, 4000, 16000, 1)
    assert (await w("GET", "/companies/money/owing")).body == [
        {"company_id": 1, "company_name": "Acme Logistics Ltd", "owed": 16000.0, "overdue": 0.0}]
    mine = (await w("GET", f"/clients/{JANE}/summary")).body
    assert (mine["billed"], mine["owed"]) == (20000, 20000) and mine["trips_upcoming"] == 2
    assert (await w("GET", "/clients/money/owing")).body == [{"client_id": JANE, "owed": 20000.0, "overdue": 0.0}]


async def test_another_agency_sees_none_of_it(w):
    from app.models.users import UserRole
    await _book(w)
    w.who.user = SimpleNamespace(id=200, tenant_id=2, role=UserRole.tenant_admin, full_name="O", is_tenant_owner=True)
    assert (await w("GET", "/companies/1/account")).code == 404
    assert (await w("GET", "/companies/money/owing")).body == []


async def test_refunds_go_back_to_the_company(w):
    from app.models.bookings import Booking
    from app.services.invoices import set_invoice_total
    b = (await _book(w)).body
    await _share(w, b["id"])
    await _pay(w, b["id"], "10000")
    booking = await w.db.get(Booking, b["id"])
    set_invoice_total(await _invoice(w, b["id"]), booking, D("7000"), "Late car", below_paid_ok=True)
    await w.db.commit()
    owed = (await w("GET", "/refunds/owed")).body
    assert (owed[0]["client_name"], owed[0]["client_id"], owed[0]["company_id"]) == ("Acme Logistics Ltd", None, 1)
    r = await w("POST", f"/refunds/bookings/{b['id']}", json={"amount": 3000, "method": "mpesa", "reference": "QWE123RTY4"})
    assert r.code == 201, r.body
    row = (await w("GET", "/refunds/")).body[0]
    assert (row["client_name"], row["client_id"], row["company_id"]) == ("Acme Logistics Ltd", None, 1)


async def test_payments_and_history_name_the_company(w):
    from sqlalchemy.orm import selectinload
    from app.models.activity_log import ActivityLog
    from app.models.bookings import Booking
    from app.models.invoices import Invoice
    from app.models.payments import Payment
    from app.schemas.payment import PaymentOut
    from app.services.activity_logs.payment import PaymentActivityLogger
    b = (await _book(w)).body
    p = await _pay(w, b["id"], "10000")
    w.db.expunge_all()
    p = (await w.db.execute(select(Payment).options(
        selectinload(Payment.invoice).selectinload(Invoice.booking).selectinload(Booking.client)
    ).where(Payment.id == p.id))).scalars().one()
    out = PaymentOut.model_validate(p)
    assert (out.client_name, out.client_id, out.company_id) == ("Acme Logistics Ltd", None, 1)
    await PaymentActivityLogger.on_recorded(w.db, 1, 100, p, "INV1")
    await w.db.commit()
    log = (await w.db.execute(select(ActivityLog).where(ActivityLog.action == "payment_received"))).scalars().first()
    assert log.summary["headline"].startswith("Acme Logistics Ltd paid")


async def test_the_receipt_check_page_names_the_company(w):
    b = (await _book(w)).body
    inv = await _invoice(w, b["id"])
    inv.check_token = "chk1"
    await w.db.commit()
    from app.routers.check import receipt_data
    assert (await receipt_data(w.db, inv))["payer"] == "Acme Logistics Ltd"


async def test_a_company_with_trips_cant_be_archived(w):
    from app.models.bookings import Booking, BookingStatus
    b = (await _book(w)).body
    r = await w("POST", "/companies/1/archive")
    assert r.code == 400 and "1 trip booked" in str(r.body)
    (await w.db.get(Booking, b["id"])).status = BookingStatus.cancelled
    await w.db.commit()
    assert (await w("POST", "/companies/1/archive")).code == 200


async def _edit(w, booking_id, **data):
    from app.models.bookings import Booking
    from app.models.users import User
    from app.services import booking_edit
    booking = (await w.db.execute(select(Booking).where(Booking.id == booking_id))).scalars().one()
    await booking_edit.apply_edit(w.db, booking, data, user=await w.db.get(User, 100))
    return booking


async def test_edit_keeps_the_trip_with_the_companys_staff(w):
    from app.core.errors import ConflictError
    b = (await _book(w)).body
    booking = await _edit(w, b["id"], company_order_number="LPO 5", company_approved_by="Tom Mboya")
    assert (booking.company_order_number, booking.company_approved_by) == ("LPO 5", "Tom Mboya")
    booking = await _edit(w, b["id"], client_id=PETER)
    assert booking.client_id == PETER and booking.company_id == COMPANY
    with pytest.raises(ConflictError) as e:
        await _edit(w, b["id"], client_id=STRANGER)
    assert e.value.response.title == "Not Their Staff"
    private = (await _book(w, car=2, company=None)).body
    assert (await _edit(w, private["id"], company_order_number="X", notes="n")).company_order_number is None


async def test_a_new_price_alone_doesnt_ask_the_driver_to_sign_again(w):
    from app.models.contracts import Contract, ContractStatus
    for company, version in ((COMPANY, 1), (None, 2)):
        b = (await _book(w, company=company, car=1 if company else 2)).body
        c = (await w.db.execute(select(Contract).where(Contract.booking_id == b["id"]))).scalars().one()
        c.signed_by_client, c.status, c.client_signed_at = True, ContractStatus.signed, datetime.now(timezone.utc)
        await w.db.commit()
        await _edit(w, b["id"], delivery_fee=D("1000"))
        assert (c.version or 1) == version
