"""Corporate clients, step 2 part B (user decisions 2027-01-02): a company signs its terms once by
link, its trips can't start before that (unless an admin allows one), and a trip's contract names
the company as the hirer. Needs a THROWAWAY Postgres: see tests/_realdb.py.
"""
from datetime import timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from _realdb import requires_test_db
from test_company_bookings_realdb import COMPANY, JANE, _book, w as _w  # noqa: F401

pytestmark = [pytest.mark.asyncio, requires_test_db]
w = _w
PNG = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg=="


@pytest.fixture(autouse=True)
def _no_outside(monkeypatch):
    from app.companies import terms_router

    async def upload(**_k):
        return "https://files.example.test/signature.png"

    async def nothing(*_a, **_k):
        return None
    monkeypatch.setattr(terms_router, "upload_file", upload)
    monkeypatch.setattr(terms_router, "invalidate_booking_cache", nothing)


async def _sent(w):
    r = await w("POST", f"/companies/{COMPANY}/terms/send")
    assert r.code == 200, r.body
    return r.body["versions"][0]["link"].rsplit("/", 1)[1]


async def _sign(w, token, **changes):
    page = (await w("GET", f"/company-terms/public/{token}")).body
    body = dict(signer_name="Grace Njeri", signer_title="Director", authorised=True,
                wording_hash=page.get("wording_hash", "x"), signature=PNG) | changes
    return await w("POST", f"/company-terms/public/{token}/sign", json=body)


async def _signed(w):
    r = await _sign(w, await _sent(w))
    assert r.code == 200, r.body
    return r.body


async def _blockers(w, booking_id):
    from app.models.bookings import Booking
    from app.services.booking_lifecycle import BookingLifecycleService
    b = (await w.db.execute(select(Booking).where(Booking.id == booking_id))).scalars().one()
    return await BookingLifecycleService._start_preconditions(w.db, b)


async def _reword(w, text="The company pays within an hour."):
    from app.models.tenant_policies import TenantPolicy
    w.db.add(TenantPolicy(tenant_id=1, category="company_terms", clause_key="payment", title="Payment", content=text))
    await w.db.commit()


async def _company(w, company_id=COMPANY):
    from app.companies.models import Company
    return (await w.db.execute(select(Company).where(Company.id == company_id))).scalars().one()


async def test_send_read_and_sign(w):
    before = (await w("GET", "/companies/1/terms")).body
    assert (before["state"], before["in_force"], before["versions"]) == ("unsigned", False, [])
    assert before["send_to_name"] == "Grace Njeri"
    token = await _sent(w)
    page = (await w("GET", f"/company-terms/public/{token}")).body
    assert page["company"]["name"] == "Acme Logistics Ltd" and page["status"] == "sent" and len(page["clauses"]) == 14
    signed = await _sign(w, token)
    assert signed.code == 200 and signed.body["signer_name"] == "Grace Njeri"
    after = (await w("GET", "/companies/1/terms")).body
    assert (after["state"], after["in_force"]) == ("signed", True)
    assert after["versions"][0]["link"] is None
    assert [c["terms_signed"] for c in (await w("GET", "/companies/")).body if c["id"] == 1] == [True]
    # Once only, and there is nothing new to send.
    assert (await _sign(w, token)).code == 400
    assert (await w("POST", "/companies/1/terms/send")).code == 400


async def test_the_link_stays_the_same_until_it_expires(w):
    from app.companies.models import CompanyTerms
    from app.companies.service import now
    token = await _sent(w)
    assert await _sent(w) == token
    t = (await w.db.execute(select(CompanyTerms))).scalars().one()
    t.share_token_expires_at = now() - timedelta(minutes=1)
    await w.db.commit()
    assert (await w("GET", f"/company-terms/public/{token}")).code == 410
    assert await _sent(w) != token
    assert (await w("GET", f"/company-terms/public/{token}")).code == 404
    assert len((await w("GET", "/companies/1/terms")).body["versions"]) == 1


async def test_signing_needs_the_box_ticked_and_the_same_words(w):
    token = await _sent(w)
    page = (await w("GET", f"/company-terms/public/{token}")).body
    assert (await _sign(w, token, authorised=False)).code == 400
    assert (await _sign(w, token, signer_name="  ")).code == 422
    await _reword(w)
    r = await _sign(w, token, wording_hash=page["wording_hash"])
    assert r.code == 409 and "Changed" in str(r.body)
    assert (await _sign(w, token)).code == 200


async def test_only_an_approved_company_of_this_agency(w):
    assert (await w("POST", "/companies/2/terms/send")).code == 400
    assert (await w("POST", "/companies/3/terms/send")).code == 404
    assert (await w("GET", "/companies/3/terms")).code == 404
    token = await _sent(w)
    (await _company(w)).status = "suspended"
    await w.db.commit()
    assert (await _sign(w, token)).code == 400


async def test_new_wording_asks_again_but_keeps_trips_going(w):
    await _signed(w)
    b = (await _book(w)).body
    await _reword(w)
    now_ = (await w("GET", "/companies/1/terms")).body
    assert (now_["state"], now_["in_force"]) == ("changed", True)
    assert "company_terms" not in await _blockers(w, b["id"])
    from app.companies.models import CompanyTerms
    first = (await w.db.execute(select(CompanyTerms))).scalars().one()
    assert "within an hour" not in str(first.clauses)
    await _signed(w)
    rows = (await w("GET", "/companies/1/terms")).body
    assert rows["state"] == "signed" and [v["version"] for v in rows["versions"]] == [2, 1]


async def test_a_different_legal_company_must_sign_again(w):
    await _signed(w)
    b = (await _book(w)).body
    (await _company(w)).tax_id = "P999999999Z"
    await w.db.commit()
    now_ = (await w("GET", "/companies/1/terms")).body
    assert (now_["state"], now_["in_force"]) == ("details", False)
    assert "company_terms" in await _blockers(w, b["id"])


async def test_trips_wait_for_the_terms(w):
    b = (await _book(w)).body
    private = (await _book(w, car=2, company=None)).body
    assert "company_terms" in await _blockers(w, b["id"])
    assert "company_terms" not in await _blockers(w, private["id"])
    await _signed(w)
    assert "company_terms" not in await _blockers(w, b["id"])


async def test_start_trip_says_why(w, monkeypatch):
    from app.core.errors import ConflictError
    from app.services.booking_lifecycle import BookingLifecycleService as S
    b = (await _book(w)).body
    from app.models.bookings import Booking, BookingStatus
    (await w.db.get(Booking, b["id"])).status = BookingStatus.confirmed
    await w.db.commit()

    async def only_terms(*_a, **_k):
        return ["company_terms"]
    monkeypatch.setattr(S, "_start_preconditions", only_terms)
    with pytest.raises(ConflictError) as e:
        await S.start_trip(w.db, b["id"], SimpleNamespace(id=100, tenant_id=1))
    assert "Acme Logistics Ltd" in e.value.response.message


async def test_an_admin_allows_one_trip(w):
    from app.models.users import UserRole
    b, other = (await _book(w)).body, (await _book(w, car=2)).body
    url = f"/companies/trips/{b['id']}/allow-without-terms"
    w.who.user.role = UserRole.tenant_staff if hasattr(UserRole, "tenant_staff") else next(r for r in UserRole if r.value not in ("tenant_admin", "super_admin"))
    assert (await w("POST", url, json={"reason": "Director is travelling"})).code == 403
    w.who.user.role = UserRole.tenant_admin
    assert (await w("POST", url, json={"reason": ""})).code == 422
    assert (await w("POST", url, json={"reason": "Director is travelling"})).code == 200
    assert "company_terms" not in await _blockers(w, b["id"])
    assert "company_terms" in await _blockers(w, other["id"])
    assert (await w("POST", url, json={"reason": "again"})).code == 400
    private = (await _book(w, car=3, company=None)).body
    assert (await w("POST", f"/companies/trips/{private['id']}/allow-without-terms", json={"reason": "why not"})).code == 400
    w.who.user.tenant_id = 2
    assert (await w("POST", f"/companies/trips/{other['id']}/allow-without-terms", json={"reason": "not mine"})).code == 404


async def _contract(w, booking_id):
    from app.models.contracts import Contract
    return (await w.db.execute(select(Contract).where(Contract.booking_id == booking_id))).scalars().one()


async def test_the_contract_names_the_company_as_hirer(w):
    from app.models.bookings import Booking
    from app.services import contract_price
    b, private = (await _book(w)).body, (await _book(w, car=2, company=None)).body
    booking = await w.db.get(Booking, b["id"])
    hirer = (await contract_price.live_snapshot(w.db, booking))["company"]
    assert hirer["name"] == "Acme Logistics Ltd" and hirer["person_role"] == "driver" and hirer["terms"] is None
    assert "had not signed" in hirer["words"][-1] and "Jane Otieno" in hirer["words"][0]
    assert "company" not in await contract_price.live_snapshot(w.db, await w.db.get(Booking, private["id"]))
    await _signed(w)
    assert "version 1" in (await contract_price.live_snapshot(w.db, booking))["company"]["words"][-1]
    booking.service_type = "pro_driver"
    assert (await contract_price.live_snapshot(w.db, booking))["company"]["person_role"] == "passenger"


async def test_a_signed_contract_keeps_its_hirer(w):
    from app.models.bookings import Booking
    from app.services import contract_price
    await _signed(w)
    b = (await _book(w)).body
    booking, c = await w.db.get(Booking, b["id"]), await _contract(w, b["id"])
    contract_price.freeze(c, await contract_price.live_snapshot(w.db, booking))
    c.signed_by_client = True
    (await _company(w)).name = "Renamed Ltd"
    await w.db.commit()
    assert contract_price.view(await contract_price.shown(w.db, c, booking))["hirer"]["name"] == "Acme Logistics Ltd"
    from app.routers.contract.check import agreement_data
    assert (await agreement_data(w.db, c))["renter"] == "Acme Logistics Ltd"


async def test_the_driver_sees_who_hires_and_no_money(w):
    b = (await _book(w)).body
    c = await _contract(w, b["id"])
    c.share_token = "tok-hirer"
    await w.db.commit()
    page = (await w("GET", "/contracts/public/tok-hirer")).body
    assert page["hirer"]["name"] == "Acme Logistics Ltd" and set(page["hirer"]) == {"name", "person_role", "words"}
    assert page["total_amount"] is None and page["invoice_token"] is None
    assert not [p for p in page["effective_policies"] if p["category"] == "company_terms"]


async def test_company_terms_stay_off_trip_contracts(w):
    from app.models.tenant_policies import PolicyCategory
    from app.services.business_policy import category_labels, default_document, get_effective_policy_document
    await _reword(w)
    assert set(await get_effective_policy_document(w.db, 1)) == {"agency_policies", "statutory_declaration", "general_conditions"}
    assert len(category_labels()) == 4 and len(default_document()["company_terms"]) == 14
    assert "within an hour" in str(await get_effective_policy_document(w.db, 1, (PolicyCategory.company_terms,)))


async def test_the_pdf_page_has_the_parties_and_the_signature(w, monkeypatch):
    from app.companies import terms_pdf
    from app.companies.models import CompanyTerms

    async def signature(ref, *_a):
        return ref
    monkeypatch.setattr(terms_pdf, "resolve_signature_data_uri", signature)
    await _sent(w)
    t, company = (await w.db.execute(select(CompanyTerms))).scalars().one(), await _company(w)
    html, footer = await terms_pdf.render_html(w.db, t, company)
    assert "Waiting for a signature" in html and "NOT SIGNED" in footer
    await _signed(w)
    t = (await w.db.execute(select(CompanyTerms).execution_options(populate_existing=True))).scalars().one()
    html, footer = await terms_pdf.render_html(w.db, t, company)
    assert "Grace Njeri" in html and "P051234567X" in html and "signature.png" in html and "FINGERPRINT" in footer
    assert terms_pdf.file_name(company, t) == "company-terms-acme-logistics-ltd-v1.pdf"
