"""Signed contracts keep their original; the public check page tells genuine from fake (2026-12-30).

- After signing, the PDF is saved as the original with its SHA-256 and seal code;
  every later print of that version reuses the saved code.
- A newer version makes the older one expired; it is never changed.
- The check page shows versions and statuses without personal data; the seal code
  printed on a copy says whether it is genuine and opens the original.
- Contracts signed before this have no original, and none is made up.

Needs a THROWAWAY Postgres: see tests/_realdb.py. Files go to a temporary folder
(the local storage backend); nothing leaves this machine.
"""
import hashlib
from types import SimpleNamespace

import pytest

from _realdb import requires_test_db
from test_contract_price import _discount, _load, _request, _sign, _user, db  # noqa: F401

pytestmark = [pytest.mark.asyncio, requires_test_db]


@pytest.fixture(autouse=True)
def no_rate_limit():
    from app.core.limiter import limiter

    was = limiter.enabled
    limiter.enabled = False
    yield
    limiter.enabled = was


@pytest.fixture(autouse=True)
def local_files(tmp_path, monkeypatch):
    """Originals saved in a temporary folder through the local storage backend."""
    from app.core.config import get_settings
    from app.services import storage

    monkeypatch.setattr(get_settings(), "uploads_dir", str(tmp_path))
    monkeypatch.setattr(storage, "_get_upload_dir", lambda: tmp_path)
    monkeypatch.setattr(storage, "get_backend", lambda: storage.LocalDiskBackend())
    return tmp_path


@pytest.fixture(autouse=True)
def printer(monkeypatch):
    """A stand-in for Chrome: the "PDF" is the page itself, so tests can read it."""
    from app.services import contract_pdf

    class Page:
        async def setContent(self, html):
            self.html = html

        async def evaluate(self, *_a):
            return True

        async def pdf(self, **_kw):
            return b"%PDF " + self.html.encode()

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


@pytest.fixture(autouse=True)
def royride(monkeypatch):
    """Tenant 1 is the free tenant here, so contracts are drawn on Premium."""
    from app.services import document_templates

    monkeypatch.setattr(document_templates, "is_free_tenant", lambda tenant_id: tenant_id == 1)


async def _keep(db):
    from app.services import contract_originals

    contract, _b = await _load(db)
    original = await contract_originals.keep(db, contract)
    await db.commit()
    if original is None:
        return None
    await db.refresh(original)
    # A plain copy: the helpers reload (expire) everything between steps.
    return SimpleNamespace(**{c.name: getattr(original, c.name) for c in original.__table__.columns})


async def _check(db):
    from app.routers.contract.check import check_contract

    contract, _b = await _load(db)
    return await check_contract(_request(), contract.check_token, db=db)


async def _verify(db, code):
    from app.routers.contract.check import SealCode, verify_seal

    contract, _b = await _load(db)
    return await verify_seal(_request(), contract.check_token, SealCode(seal_code=code), db=db)


async def test_signing_keeps_the_original_with_its_seal(db, monkeypatch):
    from app.services import contract_originals, invoice_pdf

    links = []
    real_qr = invoice_pdf._qr_svg
    monkeypatch.setattr(invoice_pdf, "_qr_svg", lambda url, colour: links.append(url) or real_qr(url, colour))
    await _sign(db)
    original = await _keep(db)
    contract, _b = await _load(db)
    pdf = await contract_originals.fetch(original)
    assert pdf and hashlib.sha256(pdf).hexdigest() == original.sha256
    assert original.seal_code.encode() in pdf and original.version == 1 and original.template == "premium@2"  # Royride previews Premium 2
    # The QR leads to the check page on Rental Garage's website.
    assert links[-1] == f"https://rentalgarage.co.ke/check/{contract.check_token}"
    assert (await _keep(db)).id == original.id  # kept once


async def test_a_reprint_carries_the_saved_seal_even_if_its_facts_drift(db):
    from app.services import contract_pdf, contract_seal

    await _sign(db)
    original = await _keep(db)
    contract, _b = await _load(db)
    contract.signed_terms = {**contract.signed_terms, "drift": True}  # would change a computed code
    assert contract_seal.code(contract) != original.seal_code
    pdf = await contract_pdf.generate_contract_pdf(contract, db)
    assert original.seal_code.encode() in pdf


async def test_a_tampered_stored_file_is_refused(db, local_files):
    from app.services import contract_originals

    await _sign(db)
    original = await _keep(db)
    stored = next(p for p in local_files.rglob("*.pdf"))
    stored.write_bytes(stored.read_bytes().replace(b"Rental Agreement", b"Rental Agreemant"))
    assert await contract_originals.fetch(original) is None


async def test_check_page_shows_versions_and_no_personal_data(db):
    await _discount(db, "16000")
    await _sign(db)
    first = await _keep(db)
    await _discount(db, "15000")  # changed after signing: version 2 goes back for signing
    page = await _check(db)
    assert page["renter"] == "J. W" and page["current_version"] == 2
    assert [(v["version"], v["status"], v["has_original"]) for v in page["versions"]] == [
        (2, "awaiting_signature", False), (1, "expired", True)]
    text = str(page)
    assert "ctok" not in text and first.seal_code not in text  # no signing link, no seal codes

    await _sign(db)
    second = await _keep(db)
    page = await _check(db)
    assert [(v["version"], v["status"]) for v in page["versions"]] == [(2, "valid"), (1, "expired")]
    assert (await _verify(db, second.seal_code))["status"] == "valid"
    old = await _verify(db, first.seal_code.lower().replace("-", " "))  # typed loosely
    assert old["matched"] and old["version"] == 1 and old["status"] == "expired"
    assert (await _verify(db, "ABCD-EFGH-JKMN"))["matched"] is False


async def test_the_original_opens_only_with_its_seal_code(db):
    from app.core.errors import NotFoundError
    from app.routers.contract.check import SealCode, original_pdf

    await _sign(db)
    original = await _keep(db)
    contract, _b = await _load(db)
    response = await original_pdf(_request(), contract.check_token, SealCode(seal_code=original.seal_code), db=db)
    assert hashlib.sha256(response.body).hexdigest() == original.sha256
    with pytest.raises(NotFoundError):
        await original_pdf(_request(), contract.check_token, SealCode(seal_code="ABCD-EFGH-JKMN"), db=db)


async def test_signed_before_originals_has_none_and_none_is_made(db):
    from app.core.errors import NotFoundError
    from app.routers.contract.management import download_contract_original

    await _sign(db)
    contract, _b = await _load(db)
    contract.template = contract.template_source = None  # as every contract signed before this release
    await db.commit()
    assert await _keep(db) is None
    with pytest.raises(NotFoundError):
        await download_contract_original(_request(), 1, 1, db=db, current_user=_user())
    assert (await _check(db))["versions"][0] == {**(await _check(db))["versions"][0], "status": "valid",
                                                 "has_original": False}


async def test_the_agency_gets_the_original_and_a_missed_one_is_saved_then(db):
    from app.routers.contract.management import download_contract_original
    from app.services import contract_originals

    await _sign(db)  # the after-signing save didn't run (as after a restart)
    response = await download_contract_original(_request(), 1, 1, db=db, current_user=_user())
    kept = await contract_originals.original_of(db, 1, 1)
    assert kept and hashlib.sha256(response.body).hexdigest() == kept.sha256


async def test_unknown_check_link(db):
    from app.core.errors import NotFoundError
    from app.routers.contract.check import check_contract

    with pytest.raises(NotFoundError):
        await check_contract(_request(), "not-a-real-token", db=db)
