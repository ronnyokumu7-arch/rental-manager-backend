"""Partner contracts: wording, fingerprint, signatures and start dates (pure, no database)."""
import base64
from datetime import date, timedelta

import pytest
from pydantic import ValidationError

from app.core.errors import BadRequestError
from app.partners.contract_terms import DEFAULT_CLAUSES, payday_text, terms_hash
from app.partners.contracts import SignIn, check_start_date, decode_signature, signer_name
from app.partners.models import PartnerAgreement

PNG = base64.b64encode(
    base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNkYAAAAAYAAjCB0C8AAAAASUVORK5CYII=")
).decode()
TODAY = date(2027, 3, 10)


def test_default_wording_has_the_agreed_terms():
    text = " ".join(c.content for c in DEFAULT_CLAUSES)
    assert len({c.key for c in DEFAULT_CLAUSES}) == len(DEFAULT_CLAUSES)
    assert "14 days' notice" in text and "30 days' notice" in text
    assert "insurance, servicing, tyres and repairs from normal wear" in text
    assert "12 hours or more" in text
    assert "never sees the Agency's clients' details or what the clients pay" in text


def test_fingerprint_changes_with_any_word():
    terms = {"clauses": [{"title": "A", "content": "B"}], "payday": "The 1st of each month"}
    same = {"payday": "The 1st of each month", "clauses": [{"content": "B", "title": "A"}]}
    assert terms_hash(terms) == terms_hash(same)  # key order doesn't matter
    changed = {**terms, "payday": "The 2nd of each month"}
    assert terms_hash(terms) != terms_hash(changed)
    assert len(terms_hash(terms)) == 64


@pytest.mark.parametrize("day, text", [(1, "The 1st"), (2, "The 2nd"), (3, "The 3rd"), (11, "The 11th"), (22, "The 22nd")])
def test_payday_wording(day, text):
    assert payday_text(day).startswith(text)


def test_late_payday_mentions_short_months():
    assert "shorter" in payday_text(30) and "shorter" not in payday_text(28)


def test_png_signature_accepted():
    assert decode_signature(f"data:image/png;base64,{PNG}").startswith(b"\x89PNG")


@pytest.mark.parametrize(
    "value",
    [
        "not a data url",
        "data:image/svg+xml;base64,PHN2Zz48L3N2Zz4=",            # not a PNG
        "data:image/png;base64,%%%%",                              # not base64
        "data:image/png;base64," + base64.b64encode(b"GIF89a....").decode(),  # claims PNG, isn't
    ],
)
def test_bad_signatures_refused(value):
    with pytest.raises(BadRequestError):
        decode_signature(value)


def test_signer_name_comes_from_the_account_not_the_form():
    assert signer_name("  Jane   Wanjiru ") == "Jane Wanjiru"
    assert SignIn(signature="x" * 30, agree=True).agree is True
    with pytest.raises(ValidationError):
        SignIn(signer_name="Someone Else", signature="x" * 30, agree=True)


def test_start_date_window():
    check_start_date(TODAY, TODAY, None)
    check_start_date(TODAY - timedelta(days=365), TODAY, None)
    check_start_date(TODAY + timedelta(days=90), TODAY, None)
    for bad in (TODAY - timedelta(days=366), TODAY + timedelta(days=91)):
        with pytest.raises(BadRequestError):
            check_start_date(bad, TODAY, None)


def test_new_partnership_starts_after_the_last_one_ended():
    previous = PartnerAgreement(starts_on=TODAY - timedelta(days=100), ended_on=TODAY - timedelta(days=5))
    with pytest.raises(BadRequestError):
        check_start_date(TODAY - timedelta(days=5), TODAY, previous)
    check_start_date(TODAY - timedelta(days=4), TODAY, previous)
