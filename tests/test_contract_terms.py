"""Per-car insurance excess and the deposit in the contract (user decisions 2026-12-24)."""
from decimal import Decimal
from types import SimpleNamespace

from app.models.tenant_policies import DEFAULT_POLICY_DOCUMENT, PolicyCategory
from app.services import contract_terms as ct


def _doc():
    """The default merged document, shaped like get_effective_policy_document()."""
    return {
        cat.value: [{**c, "category": cat.value} for c in clauses]
        for cat, clauses in DEFAULT_POLICY_DOCUMENT.items()
    }


def _car(**kw):
    base = dict(insurance_company=None, insurance_cover=None, excess_amount=None, excess_percent=None)
    return SimpleNamespace(**{**base, **kw})


def _booking(deposit="0"):
    return SimpleNamespace(currency_code="KES", deposit_amount=Decimal(deposit))


def _clause(doc, key):
    return next((c for c in doc["agency_policies"] if c["clause_key"] == key), None)


def test_excess_wording():
    t = lambda **kw: ct.excess_text({"currency": "KES", **kw})
    assert t(excess_amount="50000.00") == "KES 50,000"
    assert t(excess_percent="2.50", excess_amount="15000") == "2.5% of the claim (at least KES 15,000)"
    assert t(excess_percent="10.00") == "10% of the claim"
    assert t(excess_amount="0") is None and t() is None


def test_excess_clause_only_when_the_car_has_one():
    terms = ct.terms_for(None, _booking(), _car())
    assert _clause(ct.apply_terms(_doc(), terms), "insurance_excess") is None

    car = _car(insurance_company="Jubilee Insurance", insurance_cover="comprehensive",
               excess_percent=Decimal("2.5"), excess_amount=Decimal("15000"))
    doc = ct.apply_terms(_doc(), ct.terms_for(None, _booking(), car))
    text = _clause(doc, "insurance_excess")["content"]
    assert "Jubilee Insurance" in text and "comprehensive cover" in text
    assert "2.5% of the claim (at least KES 15,000)" in text and "{" not in text


def test_deposit_clause_follows_the_booking():
    assert _clause(ct.apply_terms(_doc(), ct.terms_for(None, _booking("0"), _car())), "deposit") is None
    doc = ct.apply_terms(_doc(), ct.terms_for(None, _booking("5000"), _car()))
    assert "KES 5,000" in _clause(doc, "deposit")["content"]


def test_signing_freezes_the_figures():
    car = _car(insurance_company="Jubilee", insurance_cover="third_party_only", excess_amount=Decimal("50000"))
    booking = _booking("5000")
    contract = SimpleNamespace(signed_terms=None, signed_by_client=False)
    ct.freeze(contract, booking, car)
    contract.signed_by_client = True
    car.excess_amount = Decimal("80000")          # edited after signing
    booking.deposit_amount = Decimal("0")
    terms = ct.terms_for(contract, booking, car)
    assert ct.excess_text(terms) == "KES 50,000" and terms["deposit"] == "5000"
    # Stored as plain strings: it goes into a JSON column.
    assert all(v is None or isinstance(v, str) for v in contract.signed_terms.values())


def test_contract_signed_before_this_gains_no_excess_clause():
    car = _car(excess_amount=Decimal("50000"))
    old = SimpleNamespace(signed_terms=None, signed_by_client=True)
    assert ct.excess_text(ct.terms_for(old, _booking(), car)) is None
    unsigned = SimpleNamespace(signed_terms=None, signed_by_client=False)
    assert ct.excess_text(ct.terms_for(unsigned, _booking(), car)) == "KES 50,000"


def test_agency_wording_and_stray_braces():
    doc = _doc()
    doc["agency_policies"].append({"clause_key": None, "title": "Our {excess} rule",
                                   "content": "Pay {excess}. Keep {this} as typed.", "category": "agency_policies"})
    out = ct.apply_terms(doc, ct.terms_for(None, _booking(), _car(excess_amount=Decimal("30000"))))
    custom = out["agency_policies"][-1]
    assert custom["title"] == "Our KES 30,000 rule" and custom["content"] == "Pay KES 30,000. Keep {this} as typed."
    assert "{excess}" in _doc()["agency_policies"][3]["content"]      # the original isn't changed


def test_cover_choices_match_the_schema():
    from typing import get_args

    from app.schemas.vehicle import InsuranceCover

    assert set(get_args(InsuranceCover)) == set(ct.COVERS) == set(ct.COVER_LABELS)
    assert PolicyCategory.agency_policies in DEFAULT_POLICY_DOCUMENT
