"""Invoice and receipt PDFs against a real database WITH the live row security.

Needs INVOICE_TEST_DATABASE_URL: a local throwaway *test* database built from the
live structure (pg_restore --schema-only) and migrated to head, connecting as a
NON-superuser that owns the tables (FORCE ROW LEVEL SECURITY applies). Rows are
added under system context and removed again afterwards.

The PDF step itself is swapped for one that returns the page's HTML, so the
tests read what the document says without needing Chrome.
"""
import os
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from tests._realdb import is_safe_local_test_db

DB = os.environ.get("INVOICE_TEST_DATABASE_URL", "")
pytestmark = pytest.mark.skipif(
    not is_safe_local_test_db(DB), reason="needs INVOICE_TEST_DATABASE_URL (local migrated test database)"
)

NOW = datetime.now(timezone.utc).replace(microsecond=0)
DAY = timedelta(days=1)
A, B = 9701, 9702

SEED = """
INSERT INTO tenants (id, name, email) VALUES (9701, 'RECEIPT AGENCY A', 'a@receipt.test'), (9702, 'RECEIPT AGENCY B', 'b@receipt.test');
INSERT INTO tenant_profiles (tenant_id, company_name, contract_prefix, tax_number, mpesa_paybill)
  VALUES (9701, 'RECEIPT AGENCY A', 'RA', 'P000111222Z', '522533');
INSERT INTO clients (id, tenant_id, full_name, phone, tax_pin) VALUES (9701, 9701, 'Ann Client', '+254700000001', 'A009158579K'),
  (9702, 9702, 'Ben Client', '+254700000002', NULL);
INSERT INTO vehicles (id, tenant_id, make, model, year, plate_number, daily_rate)
  VALUES (9701, 9701, 'Toyota', 'Prado', 2018, 'KRC001A', 5000), (9702, 9702, 'Mazda', 'Demio', 2017, 'KRC002B', 3000);
INSERT INTO bookings (id, tenant_id, client_id, vehicle_id, booking_number, currency_code, start_date, end_date,
                      status, total_amount, daily_rate, billable_days, is_archived) VALUES
  (9701, 9701, 9701, 9701, 'RB1', 'KES', :s, :e, 'confirmed', 10000, 5000, 2, false),
  (9702, 9702, 9702, 9702, 'RB2', 'KES', :s, :e, 'confirmed', 6000, 3000, 2, false);
INSERT INTO invoices (id, tenant_id, booking_id, invoice_number, status, amount_due, amount_paid, currency_code,
                      discount_amount, due_date, created_at) VALUES
  (9701, 9701, 9701, 'RINV-1', 'draft', 10000, 0, 'KES', 0, :due, :now),
  (9702, 9701, 9701, 'RINV-2', 'partially_paid', 10000, 4000, 'KES', 0, :due, :now),
  (9703, 9701, 9701, 'RINV-3', 'paid', 10000, 10000, 'KES', 0, :due, :now),
  (9704, 9702, 9702, 'RINV-B', 'paid', 6000, 6000, 'KES', 0, :due, :now);
INSERT INTO payments (id, invoice_id, tenant_id, amount, currency_code, method, reference, status, paid_at) VALUES
  (9701, 9702, 9701, 4000, 'KES', 'mpesa', 'TLUAAA1111', 'completed', :now),
  (9702, 9702, 9701, 1000, 'KES', 'mpesa', 'TLUBBB2222', 'pending', :now),
  (9703, 9703, 9701, 6000, 'KES', 'mpesa', 'TLUCCC3333', 'completed', :earlier),
  (9704, 9703, 9701, 4000, 'KES', 'bank', 'FTDDD4444', 'completed', :now),
  (9705, 9704, 9702, 6000, 'KES', 'mpesa', 'TLUEEE5555', 'completed', :now);
"""

CLEAN = """
DELETE FROM receipt_originals WHERE tenant_id IN (9701, 9702);
DELETE FROM payments WHERE tenant_id IN (9701, 9702);
DELETE FROM invoices WHERE tenant_id IN (9701, 9702);
DELETE FROM bookings WHERE tenant_id IN (9701, 9702);
DELETE FROM vehicles WHERE tenant_id IN (9701, 9702);
DELETE FROM clients WHERE tenant_id IN (9701, 9702);
DELETE FROM tenant_profiles WHERE tenant_id IN (9701, 9702);
DELETE FROM tenants WHERE id IN (9701, 9702);
"""


def _engine():
    return create_async_engine(DB, poolclass=NullPool)


async def _system(sql, **params):
    engine = _engine()
    async with engine.begin() as conn:
        await conn.execute(text("SELECT set_config('app.is_system', 'true', true)"))
        for statement in [s for s in sql.split(";\n") if s.strip()]:
            used = {k: v for k, v in params.items() if f":{k}" in statement}
            await conn.execute(text(statement), used)
    await engine.dispose()


@pytest.fixture
def api(monkeypatch, tmp_path):
    import asyncio

    import app.models  # noqa: F401  (register every table, as the app does)
    import app.models.airport_transfer  # noqa: F401
    import app.models.document_registry  # noqa: F401
    from app.core.limiter import limiter
    from app.db.database import RlsAsyncSession, get_db, set_rls_context
    from app.dependencies.subscription import require_active_subscription
    from app.models.users import UserRole
    from app.routers.invoice import admin as invoice_admin
    from app.routers.payment import router as payment_router
    from app.services import invoice_pdf

    asyncio.run(_system(CLEAN))
    asyncio.run(_system(SEED, s=NOW + DAY, e=NOW + 3 * DAY, due=NOW + 5 * DAY, now=NOW, earlier=NOW - DAY))

    engine = _engine()
    maker = async_sessionmaker(engine, class_=RlsAsyncSession, expire_on_commit=False, autoflush=False)

    async def real_db():
        # As app.db.database.get_db: saved when the request ends well.
        async with maker() as session:
            try:
                yield session
                await session.commit()
            except Exception:
                await session.rollback()
                raise

    who = {"tenant": A}

    async def staff(db: AsyncSession = Depends(get_db)):
        # What sign-in does: this agency's row security, nothing else.
        await set_rls_context(db, user_id=1, tenant_id=who["tenant"])
        return SimpleNamespace(id=1, tenant_id=who["tenant"], role=UserRole.tenant_admin)

    async def html_instead_of_pdf(html):
        return html.encode()

    monkeypatch.setattr(invoice_pdf, "_print", html_instead_of_pdf)
    # Kept receipt originals go to a temporary folder, never real storage.
    from app.core.config import get_settings
    from app.services import storage

    monkeypatch.setattr(get_settings(), "uploads_dir", str(tmp_path))
    monkeypatch.setattr(storage, "_get_upload_dir", lambda: tmp_path)
    monkeypatch.setattr(storage, "get_backend", lambda: storage.LocalDiskBackend())
    app = FastAPI()
    app.state.limiter = limiter
    app.include_router(payment_router)
    app.include_router(invoice_admin.router, prefix="/invoices")
    monkeypatch.setattr(invoice_admin, "invalidate_invoice_cache", _no_cache)
    app.dependency_overrides[get_db] = real_db
    app.dependency_overrides[require_active_subscription] = staff
    was = limiter.enabled
    limiter.enabled = False
    client = TestClient(app, raise_server_exceptions=False)
    client.who = who
    yield client
    limiter.enabled = was
    asyncio.run(_system(CLEAN))
    asyncio.run(engine.dispose())


async def _no_cache(*_args, **_kwargs):
    return None


def _file(res):
    return res.headers["content-disposition"].split("filename=")[1]


def test_unpaid_invoice_says_unpaid_not_draft(api):
    res = api.get("/invoices/9701/pdf")
    assert res.status_code == 200, res.text
    page = res.text
    assert ">Invoice</h1>" in page and "Unpaid" in page and "Balance due" in page
    assert "Draft" not in page and "draft" not in page
    assert "522533" in page  # how to pay, from Settings
    assert "P000111222Z" in page  # the agency's PIN now shows
    assert "PIN A009158579K" in page  # and the client's, when on file
    assert _file(res) == "Invoice_RINV-1.pdf"


def test_part_paid_invoice_lists_the_payment_and_balance(api):
    page = api.get("/invoices/9702/pdf").text
    assert "Part paid" in page and "TLUAAA1111" in page and "6,000.00" in page
    assert "TLUBBB2222" not in page  # a reported payment not yet confirmed is not money received


def test_paid_invoice_is_a_receipt(api):
    res = api.get("/invoices/9703/pdf")
    page = res.text
    assert ">Receipt</h1>" in page and "Paid in full" in page
    assert "TLUCCC3333" in page and "FTDDD4444" in page
    assert "How to pay" not in page
    assert _file(res) == "Receipt_RINV-3.pdf"


def test_one_payment_receipt_shows_what_was_left(api):
    first = api.get("/payments/9703/receipt")
    assert first.status_code == 200, first.text
    assert "RINV-3-P1" in first.text and "6,000.00" in first.text and "4,000.00 of this invoice is still to be paid" in first.text
    second = api.get("/payments/9704/receipt").text
    assert "RINV-3-P2" in second and "now paid in full" in second
    assert "PIN A009158579K" in second
    # Seal and status: "PAID" only when the bill is cleared; a part payment says "RECEIVED".
    assert 'state-part_paid">Part payment<' in first.text and ">RECEIVED<" in first.text and ">PAID<" not in first.text
    assert 'state-paid">Paid in full<' in second and ">PAID<" in second and ">RECEIVED<" not in second
    assert _file(first) == "Receipt_RINV-3_9703.pdf"


def test_no_receipt_for_a_payment_not_confirmed(api):
    res = api.get("/payments/9702/receipt")
    assert res.status_code == 409


def test_another_agencys_payment_and_invoice_are_not_found(api):
    assert api.get("/payments/9705/receipt").status_code == 404
    assert api.get("/invoices/9704/pdf").status_code == 404
    api.who["tenant"] = B
    theirs = api.get("/payments/9705/receipt")
    assert theirs.status_code == 200 and "PIN" not in theirs.text.split("Received from")[1].split("Trip")[0]
    assert api.get("/payments/9703/receipt").status_code == 404


async def _link(invoice_id):
    engine = _engine()
    async with engine.begin() as conn:
        await conn.execute(text("SELECT set_config('app.is_system', 'true', true)"))
        row = (await conn.execute(
            text("SELECT share_token, share_token_expires_at FROM invoices WHERE id = :i"), {"i": invoice_id}
        )).one()
    await engine.dispose()
    return row


def test_qr_opens_the_invoice_page_and_keeps_one_link(api):
    import asyncio

    page = api.get("/invoices/9701/pdf").text
    assert "Scan to pay" in page and "<svg" in page.split("Scan to pay")[0][-20000:]
    token, expires = asyncio.run(_link(9701))
    assert token and expires > NOW + 29 * DAY  # works for 30 days from the print
    # Printing again, and "Copy Share Link", keep the same link: printed QR codes keep working.
    api.get("/invoices/9701/pdf")
    shared = api.post("/invoices/9701/share-link")
    assert shared.status_code == 200, shared.text
    assert shared.json()["share_token"] == token
    assert asyncio.run(_link(9701))[0] == token
    # Receipts (a paid invoice, each payment) open the check page instead (2026-12-30).
    for page in (api.get("/invoices/9703/pdf").text, api.get("/payments/9704/receipt").text):
        assert "Scan to check this receipt" in page and "rentalgarage.co.ke" in page
        assert "Scan to view online" not in page and "Scan to pay" not in page


def test_a_link_that_ran_out_is_replaced(api):
    import asyncio

    asyncio.run(_system(
        "UPDATE invoices SET share_token = 'old-link-0000', share_token_expires_at = :gone WHERE id = 9701",
        gone=NOW - DAY,
    ))
    api.get("/invoices/9701/pdf")
    token, expires = asyncio.run(_link(9701))
    assert token != "old-link-0000" and expires > NOW


def test_void_invoice_has_no_qr(api):
    import asyncio

    asyncio.run(_system("UPDATE invoices SET status = 'void' WHERE id = 9701"))
    page = api.get("/invoices/9701/pdf").text
    assert "Void" in page and "Scan to" not in page
    assert asyncio.run(_link(9701))[0] is None


def test_two_looks_own_brand_now_rental_garage_branded_saved(api, monkeypatch):
    from app.services import invoice_pdf

    # Today: the agency's own look, the QR in the top corner (before the title).
    page = api.get("/invoices/9701/pdf").text
    assert page.index('class="qr-card"') < page.index("<h1")
    assert 'class="sign-logo"' in page
    # Saved for the plans: Rental Garage's logo at the top, the QR under the note.
    monkeypatch.setattr(invoice_pdf, "_plan_style", lambda tenant_id: invoice_pdf.PLATFORM_BRAND)
    page = api.get("/invoices/9701/pdf").text
    assert page.index('alt="Rental Garage"') < page.index("<h1") < page.index('class="qr-card"')
    assert 'class="sign-logo"' not in page and "RECEIPT AGENCY A" in page.split("<h1")[0]


def test_an_unpaid_invoice_gets_a_new_seal_a_receipt_keeps_its_own(api):
    import re

    seal = re.compile(r"OFFICIAL SEAL ([A-HJ-NP-Z2-9]{4}-[A-HJ-NP-Z2-9]{4}-[A-HJ-NP-Z2-9]{4})")
    first = seal.search(api.get("/invoices/9701/pdf").text).group(1)
    again = seal.search(api.get("/invoices/9701/pdf").text).group(1)
    receipt = seal.search(api.get("/payments/9704/receipt").text).group(1)
    receipt_again = seal.search(api.get("/payments/9704/receipt").text).group(1)
    assert first != again  # the same unpaid invoice twice: two different seals
    assert receipt == receipt_again and receipt not in (first, again)  # a receipt: one seal, every print


def test_the_invoices_internal_note_is_never_printed(api):
    import asyncio

    asyncio.run(_system("UPDATE invoices SET notes = 'Auto-generated for Booking #RB1' WHERE id IN (9701, 9703)"))
    for page in (api.get("/invoices/9701/pdf").text, api.get("/invoices/9703/pdf").text,
                 api.get("/payments/9704/receipt").text):
        assert "Auto-generated" not in page and ">Note<" not in page


def test_payment_dates_have_no_time_yet(api):
    # Only the date until M-Pesa (Daraja) or the bank confirm payments themselves;
    # the trip keeps its pickup and return times.
    import re

    stamp = re.compile(r"\d{2}/\d{2}/\d{4} · \d{2}:\d{2}")
    paid = api.get("/invoices/9703/pdf").text
    rows = paid.split("Payments received")[1].split("</table>")[0]
    assert "TLUCCC3333" in rows and not stamp.search(rows)
    one = api.get("/payments/9704/receipt").text
    top = one.split("Received by")[0]  # title, dates and the amount received
    assert "FTDDD4444" in top and not stamp.search(top)
    assert stamp.search(one.split("Trip")[1])  # pickup / return still have times
