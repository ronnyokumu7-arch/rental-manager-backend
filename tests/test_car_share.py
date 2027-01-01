"""Car share links: who may share, what a visitor sees, and the plan switch (no database).

Row security for car_share_links (the visitor's code reads one row, other
agencies read none) was checked against a local copy with the live policies.
"""
import asyncio
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace

import pytest

from app.car_share import service
from app.core import plan_features
from app.models.vehicles import VehicleStatus

NOW = datetime(2027, 1, 10, 9, 0, tzinfo=timezone.utc)


def car(**kw):
    base = dict(
        id=7, tenant_id=1, make=" Toyota ", model="Prado ", year=2021, plate_number="KDK 512M", vin="SECRETVIN",
        partner_id=3, body_type="suv", seats=7, transmission="automatic", fuel_type="diesel",
        features=["Bluetooth", " ", "Bluetooth", "Reverse camera"], supports_airport_transfer=True,
        daily_rate=Decimal("14500.00"), monthly_rate=Decimal("348000"), chauffeur_daily_rate=None,
        deposit_amount=Decimal("40000"), status=VehicleStatus.available, is_archived=False,
        insurance_expiry=NOW + timedelta(days=100),
    )
    base.update(kw)
    return SimpleNamespace(**base)


def test_active_insured_cars_can_be_shared_even_while_out():
    assert service.why_not_shareable(car(), NOW) is None
    assert service.why_not_shareable(car(status=VehicleStatus.rented), NOW) is None
    assert service.why_not_shareable(car(status=VehicleStatus.maintenance), NOW) is None


@pytest.mark.parametrize("change", [
    dict(is_archived=True),
    dict(status=VehicleStatus.retired),
    dict(status=VehicleStatus.pending_activation),
    dict(insurance_expiry=None),
    dict(insurance_expiry=NOW - timedelta(minutes=1)),
])
def test_archived_inactive_or_uninsured_cars_cannot(change):
    assert service.why_not_shareable(car(**change), NOW)


def test_codes_are_long_random_and_link_safe():
    codes = {service.new_code() for _ in range(200)}
    assert len(codes) == 200
    assert all(service.CODE_PATTERN.match(c) for c in codes)
    for bad in ("", "short", "../../etc/passwd", "a" * 33, "abc def ghi jkl"):
        assert not service.CODE_PATTERN.match(bad)


class _Rows:
    def __init__(self, items):
        self._items = items

    def scalars(self):
        return self

    def first(self):
        return self._items[0] if self._items else None

    def all(self):
        return self._items


class _Db:
    """Answers the profile query, then the photo query."""

    def __init__(self, profile, photos):
        self._answers = [[profile] if profile else [], photos]

    async def execute(self, _stmt):
        return _Rows(self._answers.pop(0))


def _view(link, vehicle, profile=None, photos=("u1", "u2")):
    tenant = SimpleNamespace(id=1, name="MAWINGU", phone_number="+254700000000")
    return asyncio.run(service.public_view(_Db(profile, list(photos)), link, vehicle, tenant))


def test_the_page_shows_the_car_and_prices_but_nothing_private():
    profile = SimpleNamespace(company_name="MAWINGU CAR HIRE", logo_url="https://x/logo.png", phone="+254711111111")
    out = _view(SimpleNamespace(hide_price=False), car(), profile)
    assert out["agency"] == {"name": "MAWINGU CAR HIRE", "logo_url": "https://x/logo.png", "phone": "+254711111111"}
    assert out["car"]["make"] == "Toyota" and out["car"]["model"] == "Prado"
    assert out["car"]["features"] == ["Bluetooth", "Reverse camera"]
    assert out["prices"] == {"daily_rate": 14500, "monthly_rate": 348000, "chauffeur_daily_rate": None, "deposit": 40000}
    assert out["ask_for_price"] is False and out["photo_count"] == 2
    text = repr(out)
    for private in ("KDK", "512M", "SECRETVIN", "plate", "vin", "partner", "tenant_id", "vehicle_id", "'id'"):
        assert private not in text


def test_ask_for_price_hides_every_amount():
    out = _view(SimpleNamespace(hide_price=True), car())
    assert out["ask_for_price"] is True and out["prices"] is None
    # No daily rate on file: same as asking for the price.
    assert _view(SimpleNamespace(hide_price=False), car(daily_rate=None))["prices"] is None


def test_plan_switch(monkeypatch):
    import app.services.document_templates as templates

    monkeypatch.setattr(plan_features, "is_free_tenant", lambda tid: tid == 1)
    monkeypatch.setattr(templates, "PROMOTION", True)
    assert plan_features.has_feature("car_share_link", 5, "starter")
    monkeypatch.setattr(templates, "PROMOTION", False)
    assert plan_features.has_feature("car_share_link", 1, None)  # the free tenant, always
    assert plan_features.has_feature("car_share_link", 5, " Pro ")
    assert plan_features.has_feature("car_catalogue", 5, "enterprise")
    assert not plan_features.has_feature("car_share_link", 5, "starter")
    assert not plan_features.has_feature("car_gallery", 5, None)


def test_catalogue_card_shows_the_car_and_its_own_link_only():
    link = SimpleNamespace(code="abcdEFGH1234ijkl", hide_price=False)
    card = service.catalogue_card(car(), link, photos=3)
    assert card == {
        "code": "abcdEFGH1234ijkl", "make": "Toyota", "model": "Prado", "year": 2021, "body_type": "suv",
        "seats": 7, "transmission": "automatic", "ask_for_price": False, "daily_rate": 14500, "photo_count": 3,
    }
    for private in ("KDK", "SECRETVIN", "plate", "vin", "partner", "tenant", "'id'"):
        assert private not in repr(card)


def test_catalogue_card_follows_the_cars_ask_for_price():
    card = service.catalogue_card(car(), SimpleNamespace(code="abcdEFGH1234ijkl", hide_price=True), photos=0)
    assert card["ask_for_price"] is True and card["daily_rate"] is None
