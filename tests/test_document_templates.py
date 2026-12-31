"""Which contract template each agency gets, and signed contracts keep theirs (2026-12-30).

Plans: pay as you go and Starter get Classic; Pro and Enterprise get Premium; the
free tenant (Royride) always gets the best one, including one in preview. During the
launch promotion (PROMOTION, 2026-12-30) every agency gets the best ready one free,
and the plans only decide once it is off. A signed contract is drawn on the template
it was signed on, whatever its agency's plan becomes or the promotion does; one
signed before templates existed is Classic 1. See app/services/document_templates.py.

The real-database tests need a THROWAWAY Postgres: see tests/_realdb.py. They reuse
the contract price setup (tests/test_contract_price.py).
"""
from dataclasses import replace

import pytest

from _realdb import requires_test_db
from test_contract_price import PRINTED, _discount, _load, _pdf, _sign, db  # noqa: F401

from app.services import document_templates as dt


@pytest.fixture
def plans_decide(monkeypatch):
    """The launch promotion turned off: the plans are in charge again."""
    monkeypatch.setattr(dt, "PROMOTION", False)


@pytest.fixture
def royride(monkeypatch):
    monkeypatch.setattr(dt, "is_free_tenant", lambda tenant_id: tenant_id == 1)


# ── Who gets what ────────────────────────────────────────────────────────────────

def test_during_the_promotion_every_agency_gets_premium_free(royride):
    assert dt.PROMOTION is True and dt.CONTRACT_TEMPLATES[dt.PREMIUM].ready
    for plan in ("pay_as_you_go", "starter", "pro", "enterprise", "free_trial", None):
        assert dt.contract_choice(2, plan) == dt.Choice(dt.PREMIUM, dt.PROMO)
    assert dt.contract_choice(1, "starter") == dt.Choice(dt.PREMIUM_2, dt.FREE)  # Royride: free, not promotion


def test_premium_2_is_a_preview_and_premium_1_stays_as_it_was(royride):
    """Premium 2 reaches Royride only until it is approved; contracts signed on
    Premium 1 keep drawing with Premium 1's own, unchanged file."""
    v2 = dt.CONTRACT_TEMPLATES[dt.PREMIUM_2]
    assert (v2.ready, v2.preview) == (False, True)
    assert dt.contract_file(dt.PREMIUM) == "contract_formal.html"
    assert dt.contract_file(dt.PREMIUM_2) == "contract_formal_2.html"
    assert dt.contract_choice(2, "pro").key == dt.PREMIUM  # everyone else: Premium 1 for now
    assert set(dt.FORMAL) == {dt.PREMIUM, dt.PREMIUM_2}


def test_the_promotion_never_hands_out_a_template_still_in_preview(royride, monkeypatch):
    templates = dict(dt.CONTRACT_TEMPLATES)
    templates[dt.PREMIUM] = replace(templates[dt.PREMIUM], ready=False, preview=True)
    monkeypatch.setattr(dt, "CONTRACT_TEMPLATES", templates)
    assert dt.contract_choice(2, "pro") == dt.Choice(dt.CLASSIC, dt.PROMO)
    assert dt.contract_choice(1, "pro") == dt.Choice(dt.PREMIUM_2, dt.FREE)  # Royride still previews it


def test_without_a_preview_royride_gets_the_best_ready_one(royride, monkeypatch):
    templates = dict(dt.CONTRACT_TEMPLATES)
    for key in (dt.PREMIUM, dt.PREMIUM_2):
        templates[key] = replace(templates[key], ready=False, preview=False)
    monkeypatch.setattr(dt, "CONTRACT_TEMPLATES", templates)
    assert dt.contract_choice(1, "pro") == dt.Choice(dt.CLASSIC, dt.FREE)


def test_the_plan_table_once_the_promotion_is_off(plans_decide, royride):
    assert dt.contract_choice(2, "pay_as_you_go").key == dt.CLASSIC
    assert dt.contract_choice(2, "starter").key == dt.CLASSIC
    assert dt.contract_choice(2, "pro").key == dt.PREMIUM
    assert dt.contract_choice(2, "Enterprise ").key == dt.PREMIUM
    assert dt.contract_choice(2, "free_trial").key == dt.CLASSIC  # not decided: Classic
    assert dt.contract_choice(2, "some_new_plan").key == dt.CLASSIC


def test_royride_gets_the_best_whatever_its_plan(plans_decide, royride):
    for plan in ("pay_as_you_go", "starter", "pro", None):
        assert dt.contract_choice(1, plan) == dt.Choice(dt.PREMIUM_2, dt.FREE)


def test_without_the_free_tenant_setting_no_agency_is_free(plans_decide):
    assert dt.contract_choice(1, "starter") == dt.Choice(dt.CLASSIC, dt.PLAN)


def test_files_nothing_recorded_or_unknown_is_classic():
    classic = dt.CONTRACT_TEMPLATES[dt.CLASSIC].file
    assert classic == "contract_premium.html"  # today's contract, unchanged
    assert dt.contract_file(None) == classic
    assert dt.contract_file("gone@9") == classic
    assert dt.contract_file(dt.CLASSIC) == classic


# ── Signed contracts keep theirs ─────────────────────────────────────────────────

def _drawn(monkeypatch):
    """Records which template key each PDF was drawn with."""
    seen = []
    real = dt.contract_file

    def spy(key):
        seen.append(key)
        return real(key)

    monkeypatch.setattr(dt, "contract_file", spy)
    return seen


async def _plan(db, plan):
    from app.models.tenants import Tenant

    (await db.get(Tenant, 1)).plan = plan
    await db.commit()


@requires_test_db
@pytest.mark.asyncio
async def test_signing_records_the_template_and_a_plan_change_never_moves_it(db, monkeypatch, plans_decide):
    seen = _drawn(monkeypatch)
    await _plan(db, "pro")
    await _pdf(db, monkeypatch)
    assert seen[-1] == dt.PREMIUM  # unsigned: what the plan gives today
    await _sign(db)
    contract, _b = await _load(db)
    assert (contract.template, contract.template_source) == (dt.PREMIUM, dt.PLAN)
    await _plan(db, "pay_as_you_go")
    await _pdf(db, monkeypatch)
    assert seen[-1] == dt.PREMIUM  # signed on Premium: stays Premium


@requires_test_db
@pytest.mark.asyncio
async def test_signed_during_the_promotion_keeps_premium_after_it_ends(db, monkeypatch):
    seen = _drawn(monkeypatch)
    await _plan(db, "pay_as_you_go")
    await _sign(db)
    contract, _b = await _load(db)
    assert (contract.template, contract.template_source) == (dt.PREMIUM, dt.PROMO)
    monkeypatch.setattr(dt, "PROMOTION", False)  # later: the plans decide again
    await _pdf(db, monkeypatch)
    assert seen[-1] == dt.PREMIUM  # signed on Premium: stays Premium


@requires_test_db
@pytest.mark.asyncio
async def test_signed_before_templates_stays_classic(db, monkeypatch, plans_decide):
    seen = _drawn(monkeypatch)
    await _sign(db)
    contract, _b = await _load(db)
    contract.template = contract.template_source = None  # as every contract signed before this release
    await db.commit()
    await _plan(db, "enterprise")
    await _pdf(db, monkeypatch)
    assert seen[-1] == dt.CLASSIC


@requires_test_db
@pytest.mark.asyncio
async def test_a_kept_version_keeps_its_template_and_the_new_one_follows_the_plan(db, monkeypatch, plans_decide):
    seen = _drawn(monkeypatch)
    await _discount(db, "16000")
    await _sign(db)  # signed on Classic (plan free_trial)
    await _plan(db, "pro")
    await _discount(db, "15000")  # a new price after signing: back for signing as version 2
    contract, _b = await _load(db)
    assert contract.template is None
    await _pdf(db, monkeypatch)
    assert seen[-1] == dt.PREMIUM
    await _pdf(db, monkeypatch, version=1)
    assert seen[-1] == dt.CLASSIC


@requires_test_db
@pytest.mark.asyncio
async def test_royride_previews_premium_and_classic_prints_as_before(db, monkeypatch, royride):
    html = await _pdf(db, monkeypatch)  # Royride (tenant 1), unsigned: the preview
    assert "Rental Agreement" in html and "Signing record" in html and "1.1" in html
    assert "102.217.64.12" not in html and "Verified Web Session" not in html  # nothing made up
    assert PRINTED["displayHeaderFooter"] is True
    assert "DRAFT · NOT SIGNED" in PRINTED["footerTemplate"] and "totalPages" in PRINTED["footerTemplate"]
    assert "C1" in PRINTED["footerTemplate"]
    await _sign(db)
    contract, _b = await _load(db)
    assert (contract.template, contract.template_source) == (dt.PREMIUM_2, dt.FREE)

    monkeypatch.setattr(dt, "is_free_tenant", lambda tenant_id: False)  # any other agency
    monkeypatch.setattr(dt, "PROMOTION", False)  # on a plan that gives Classic
    contract.template = contract.template_source = None
    contract.signed_by_client = False
    from app.models.contracts import ContractStatus
    contract.status = ContractStatus.sent
    await db.commit()
    html = await _pdf(db, monkeypatch)
    assert "Master Legal Terms" in html  # Classic
    assert PRINTED == {"format": "A4", "printBackground": True, "preferCSSPageSize": True,
                       "margin": {"top": "0mm", "right": "0mm", "bottom": "0mm", "left": "0mm"}}


@requires_test_db
@pytest.mark.asyncio
async def test_a_contract_signed_on_premium_1_still_prints_as_premium_1(db, monkeypatch, royride):
    await _sign(db)
    contract, _b = await _load(db)
    html = await _pdf(db, monkeypatch)  # signed on Premium 2: the new first page, the seal on top
    assert 'class="schedule"' in html and "mix-blend-mode" not in html
    assert PRINTED["displayHeaderFooter"] is True
    contract.template = dt.PREMIUM  # as every contract signed on Premium 1 before it
    await db.commit()
    html = await _pdf(db, monkeypatch)
    assert 'class="schedule"' not in html and "mix-blend-mode: multiply" in html  # Premium 1, untouched
    assert PRINTED["displayHeaderFooter"] is True and "Signing record" in html


# ── The seal of a signed contract ────────────────────────────────────────────────

def _signed(**changes):
    from datetime import datetime, timezone
    from types import SimpleNamespace

    facts = dict(id=7, tenant_id=1, contract_number="C7", version=1, signed_by_client=True,
                 client_signed_at=datetime(2026, 12, 30, 9, 41, tzinfo=timezone.utc),
                 signed_terms={"deposit": "5000"}, signed_clauses={"from": "signing"},
                 signature_image_path="https://example.test/sig.png", template=dt.PREMIUM)
    return SimpleNamespace(**{**facts, **changes})


def test_a_signed_contract_always_has_the_same_seal_and_a_changed_one_does_not():
    from app.services import contract_seal

    first = contract_seal.code(_signed())
    assert first == contract_seal.code(_signed())  # every print of it
    assert len(first) == 14 and first.count("-") == 2
    for change in ({"version": 2}, {"signed_terms": {"deposit": "1"}}, {"signature_image_path": "other.png"},
                   {"contract_number": "C8"}, {"template": dt.CLASSIC}):
        assert contract_seal.code(_signed(**change)) != first
    assert contract_seal.code(_signed(signed_by_client=False)) is None


@requires_test_db
@pytest.mark.asyncio
async def test_premium_seal_only_once_signed_and_classic_prints_nothing_made_up(db, monkeypatch, royride):
    from app.services import contract_seal

    html = await _pdf(db, monkeypatch)  # unsigned
    assert 'class="stamp"' not in html and "DRAFT · NOT SIGNED" in PRINTED["footerTemplate"]
    await _sign(db)
    html = await _pdf(db, monkeypatch)
    contract, _b = await _load(db)
    seal = contract_seal.code(contract)
    assert 'class="stamp"' in html and seal in html and f"OFFICIAL SEAL {seal}" in PRINTED["footerTemplate"]
    assert seal in await _pdf(db, monkeypatch)  # the same seal on the next print

    monkeypatch.setattr(dt, "is_free_tenant", lambda tenant_id: False)
    contract.template = dt.CLASSIC
    await db.commit()
    html = await _pdf(db, monkeypatch)
    assert "ELECTRONIC SIGNING RECORD" in html
    assert "102.217.64.12" not in html and "Verified Web Session" not in html and "CRYPTOGRAPHIC" not in html


# ── A live contract: only what applies ───────────────────────────────────────────

def _labels(html):
    import re

    # Rows (<span class="k">) and the vehicle's schedule cells (<div class="k">).
    return set(re.findall(r'<(?:span|div) class="k">([^<]+)</(?:span|div)>', html))


async def _licence(db):
    from app.models.clients import Client

    (await db.get(Client, 1)).dl_number = "DL-1"
    await db.commit()


@requires_test_db
@pytest.mark.asyncio
async def test_premium_shows_only_what_the_booking_has(db, monkeypatch, royride):
    await _licence(db)
    html = await _pdf(db, monkeypatch)  # self-drive; the car has no VIN, policy or insurer, no destination
    labels = _labels(html)
    assert {"Plate", "Pickup Date", "Return Date"} <= labels  # no locations on this booking
    # Premium 2 leaves out the licence, the KRA PIN and the insurer; empty rows never show.
    assert not {"VIN", "Insurance", "Insurer", "Area of Use", "Email", "Licence", "KRA PIN",
                "Mileage at pick-up"} & labels
    assert "HQ Yard" not in html and "Standard Region" not in html and "—</span>" not in html
    assert "Self-drive rental agreement" in html and "Emergency contact" not in html
    assert "Vehicle handover" in html  # it has a checklist


@requires_test_db
@pytest.mark.asyncio
async def test_premium_follows_the_service(db, monkeypatch, royride):
    from app.models.bookings import Booking
    from app.models.vehicles import Vehicle

    await _licence(db)
    booking = await db.get(Booking, 1)
    booking.service_type = "pro_driver"
    (await db.get(Vehicle, 1)).vin = "JTEBH3FJ10K123456"
    await db.commit()
    html = await _pdf(db, monkeypatch)
    labels = _labels(html)
    assert "Hire Agreement" in html and "Vehicle hire with driver" in html and "The client" in html
    assert "Licence" not in labels  # the client doesn't drive
    assert not {"VIN", "Email"} & labels  # Premium 2 leaves out the VIN and the renter's email
    assert "Hire agreement" in PRINTED["footerTemplate"]
