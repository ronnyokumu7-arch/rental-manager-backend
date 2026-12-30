"""Sealed receipts against a real database WITH the live row security (2026-12-30).

Every agency: a receipt (one payment, or the paid invoice) carries the same seal
code on every print, its first print is kept as the original, its QR opens the
public check page, and the check page answers what is valid. Uses the seed and the
HTML-instead-of-PDF client of test_invoice_receipts_realdb.
"""
import asyncio
import re

import pytest
from sqlalchemy import text

from tests.test_invoice_receipts_realdb import _engine, _system, api, pytestmark  # noqa: F401

SEAL = re.compile(r"OFFICIAL SEAL ([A-HJ-NP-Z2-9]{4}-[A-HJ-NP-Z2-9]{4}-[A-HJ-NP-Z2-9]{4})")


async def _rows(sql, **params):
    engine = _engine()
    async with engine.begin() as conn:
        await conn.execute(text("SELECT set_config('app.is_system', 'true', true)"))
        rows = (await conn.execute(text(sql), params)).all()
    await engine.dispose()
    return rows


def kept(invoice_id):
    return asyncio.run(_rows(
        "SELECT kind, receipt_no, seal_code, amount, payment_id, sha256 FROM receipt_originals"
        " WHERE invoice_id = :i ORDER BY id", i=invoice_id,
    ))


def check_token(invoice_id):
    return asyncio.run(_rows("SELECT check_token FROM invoices WHERE id = :i", i=invoice_id))[0][0]


@pytest.fixture
def site(api):
    """The same client with the public check routes mounted (no sign-in)."""
    from app.routers import check

    api.app.include_router(check.router)
    return api


def seal(page):
    return SEAL.search(page).group(1)


def test_a_payment_receipt_keeps_its_first_print_and_seal(api):
    first = api.get("/payments/9703/receipt").text
    again = api.get("/payments/9703/receipt").text
    assert seal(first) == seal(again)
    rows = kept(9703)
    assert len(rows) == 1  # printed twice, kept once
    kind, number, code, amount, payment_id, sha = rows[0]
    assert (kind, number, code, payment_id) == ("payment", "RINV-3-P1", seal(first), 9703)
    assert float(amount) == 6000 and len(sha) == 64


def test_a_paid_invoice_is_kept_as_a_receipt(api):
    page = api.get("/invoices/9703/pdf").text
    assert seal(api.get("/invoices/9703/pdf").text) == seal(page)
    assert [(r[0], r[1], r[2]) for r in kept(9703)] == [("paid", "RINV-3", seal(page))]


def test_bills_not_paid_keep_nothing_and_still_say_pay(api):
    for invoice_id in (9701, 9702):
        page = api.get(f"/invoices/{invoice_id}/pdf").text
        assert "Scan to pay" in page and "check this receipt" not in page
        assert kept(invoice_id) == []


def test_a_receipt_keeps_its_number_when_an_earlier_payment_is_voided(api):
    api.get("/payments/9704/receipt")  # RINV-3-P2
    asyncio.run(_system("UPDATE payments SET status = 'failed' WHERE id = 9703"))
    page = api.get("/payments/9704/receipt").text
    assert "RINV-3-P2" in page and "RINV-3-P1" not in page


def test_the_check_page_lists_receipts_with_their_status(site):
    site.get("/payments/9703/receipt")
    site.get("/payments/9704/receipt")
    site.get("/invoices/9703/pdf")
    token = check_token(9703)
    res = site.get(f"/check/{token}")
    assert res.status_code == 200, res.text
    data = res.json()
    assert data["kind"] == "receipt" and data["invoice_number"] == "RINV-3"
    assert data["agency"] == "RECEIPT AGENCY A" and data["payer"] == "A. Client"
    assert (data["total"], data["paid"], data["balance"]) == ("10000.00", "10000.00", "0.00")
    assert {r["receipt_no"]: r["status"] for r in data["receipts"]} == {
        "RINV-3-P1": "valid", "RINV-3-P2": "valid", "RINV-3": "valid",
    }
    # Never transaction codes, phones or tax numbers.
    for private in ("TLUCCC3333", "FTDDD4444", "+254700000001", "A009158579K", "Ann Client"):
        assert private not in res.text

    # A payment voided: its receipt is cancelled; the bill changed: the paid receipt is replaced.
    asyncio.run(_system(
        "UPDATE payments SET status = 'failed' WHERE id = 9704;\n"
        "UPDATE invoices SET amount_paid = 6000, status = 'partially_paid' WHERE id = 9703"
    ))
    data = site.get(f"/check/{token}").json()
    assert {r["receipt_no"]: r["status"] for r in data["receipts"]} == {
        "RINV-3-P1": "valid", "RINV-3-P2": "cancelled", "RINV-3": "replaced",
    }
    # The invoice voided: every receipt is cancelled.
    asyncio.run(_system("UPDATE invoices SET status = 'void' WHERE id = 9703"))
    data = site.get(f"/check/{token}").json()
    assert {r["status"] for r in data["receipts"]} == {"cancelled"}


def test_the_seal_code_confirms_a_copy_and_opens_the_original(site):
    printed = site.get("/payments/9703/receipt").text
    code = seal(printed)
    token = check_token(9703)
    loose = code.replace("-", " ").lower()
    res = site.post(f"/check/{token}/verify", json={"seal_code": loose})
    assert res.status_code == 200, res.text
    data = res.json()
    assert data["matched"] is True and data["receipt_no"] == "RINV-3-P1" and data["status"] == "valid"
    assert site.post(f"/check/{token}/verify", json={"seal_code": "AAAA-BBBB-CCCC"}).json()["matched"] is False

    original = site.post(f"/check/{token}/original", json={"seal_code": code})
    assert original.status_code == 200 and original.content == printed.encode()
    assert "RINV-3-P1-original.pdf" in original.headers["content-disposition"]
    assert site.post(f"/check/{token}/original", json={"seal_code": "AAAA-BBBB-CCCC"}).status_code == 404


def test_an_unknown_or_other_invoices_token_finds_nothing(site):
    assert site.get("/check/not-a-real-token").status_code == 404
    assert site.get("/check/" + "x" * 65).status_code == 404
    # Agency B's paid invoice: its code never opens agency A's invoice.
    site.who["tenant"] = 9702
    code_b = seal(site.get("/payments/9705/receipt").text)
    res = site.post(f"/check/{check_token(9703)}/verify", json={"seal_code": code_b})
    assert res.json()["matched"] is False


def test_the_agency_sees_its_receipts_and_downloads_originals(api):
    printed = api.get("/payments/9703/receipt").text
    res = api.get("/invoices/9703/receipts")
    assert res.status_code == 200, res.text
    [row] = res.json()["receipts"]
    assert (row["receipt_no"], row["status"], row["kind"], row["amount"]) == ("RINV-3-P1", "valid", "payment", "6000.00")
    original = api.get(f"/invoices/9703/receipts/{row['id']}/original")
    assert original.status_code == 200 and original.content == printed.encode()
    # Another agency: not found, for the list and the file.
    api.who["tenant"] = 9702
    assert api.get("/invoices/9703/receipts").status_code == 404
    assert api.get(f"/invoices/9703/receipts/{row['id']}/original").status_code == 404
