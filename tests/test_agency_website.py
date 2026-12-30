"""Agency website: grouping, availability maths, listing rules and request checks (no database).

The database side, including row security between agencies, is in
tests/test_agency_website_realdb.py.
"""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from typing import get_args

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.models.vehicles import FUEL_TYPES, TRANSMISSIONS, VehicleStatus
from app.schemas.vehicle import FuelType, Transmission, VehicleUpdate
from app.website import service
from app.website.keys import hash_key, new_key
from app.website.router import EnquiryIn
from app.website.staff_router import hidden_reasons

NOW = datetime(2027, 1, 10, 9, 0, tzinfo=timezone.utc)


def car(**kw):
    base = dict(
        id=1, make="Toyota", model="Prado", seats=7, year=2018, body_type="suv",
        transmission="automatic", fuel_type="diesel", daily_rate=Decimal("14000"),
        monthly_rate=None, chauffeur_daily_rate=None, deposit_amount=Decimal("0"),
        supports_airport_transfer=False, features=[], status=VehicleStatus.available,
        show_on_website=True, insurance_expiry=NOW + timedelta(days=200),
    )
    base.update(kw)
    return SimpleNamespace(**base)


def test_choices_match_the_model():
    assert set(get_args(Transmission)) == set(TRANSMISSIONS)
    assert set(get_args(FuelType)) == set(FUEL_TYPES)


def test_website_switch_cannot_be_cleared():
    with pytest.raises(ValidationError):
        VehicleUpdate(show_on_website=None)
    assert VehicleUpdate(show_on_website=False).show_on_website is False


def test_same_make_model_and_seats_share_one_card():
    groups = service.group_cars([
        car(id=1), car(id=2, make=" toyota ", model="PRADO"), car(id=3, seats=5), car(id=4, make="Nissan", model="Note", seats=5),
    ])
    by_key = {g.key: [c.id for c in g.cars] for g in groups}
    assert by_key == {
        "nissan-note-5-seats": [4],
        "toyota-prado-5-seats": [3],
        "toyota-prado-7-seats": [1, 2],
    }


def test_group_summary_shows_ranges_and_cheapest_and_no_private_fields():
    group = service.group_cars([
        car(id=1, year=2016, daily_rate=Decimal("12000"), features=["Bluetooth"]),
        car(id=2, year=2019, daily_rate=Decimal("15000"), monthly_rate=Decimal("300000"), features=["Bluetooth", "4x4"]),
    ])[0]
    out = service._group_summary(group, {2: [11, 12], 1: [10]})
    assert out["units"] == 2
    assert (out["year_from"], out["year_to"]) == (2016, 2019)
    assert out["daily_rate_from"] == 12000
    assert out["monthly_rate_from"] == 300000
    assert out["features"] == ["4x4", "Bluetooth"]
    assert out["photo_ids"] == [11, 12]  # the newest car's photos
    # At most 4 photos a car (MAX_VEHICLE_PHOTOS), the cover first, even for a car that had more.
    assert service._group_summary(group, {2: [21, 22, 23, 24, 25, 26]})["photo_ids"] == [21, 22, 23, 24]
    for private in ("plate_number", "vin", "partner_id", "tenant_id", "id", "notes"):
        assert private not in out


def test_hire_days_count_every_started_day():
    assert service.hire_days(NOW, NOW + timedelta(hours=3)) == 1
    assert service.hire_days(NOW, NOW + timedelta(days=3)) == 3
    assert service.hire_days(NOW, NOW + timedelta(days=3, minutes=1)) == 4


def test_earliest_free_skips_past_each_clash():
    d = lambda n: NOW + timedelta(days=n)  # noqa: E731
    busy = [(d(0), d(2)), (d(3), d(5)), (d(9), d(10))]
    # 2 days needed: the gap 2→3 is too short, 5→7 fits.
    assert service._earliest_free(busy, d(0), timedelta(days=2), d(100)) == d(5)
    # Already free.
    assert service._earliest_free([], d(1), timedelta(days=2), d(100)) == d(1)
    # Insurance runs out before a long enough gap.
    assert service._earliest_free(busy, d(0), timedelta(days=2), d(6)) is None


@pytest.mark.parametrize(
    "change,reason",
    [
        ({"show_on_website": False}, "switched_off"),
        ({"body_type": None}, "no_body_type"),
        ({"seats": None}, "no_seats"),
        ({"daily_rate": Decimal("0")}, "no_daily_rate"),
        ({"insurance_expiry": None}, "insurance_expired"),
        ({"insurance_expiry": NOW - timedelta(days=1)}, "insurance_expired"),
        ({"status": VehicleStatus.retired}, "not_active"),
        ({"status": VehicleStatus.pending_activation}, "not_active"),
    ],
)
def test_why_a_car_is_hidden(change, reason):
    assert hidden_reasons(car(**change), NOW) == [reason]


def test_a_complete_insured_car_is_listed():
    assert hidden_reasons(car(), NOW) == []
    assert hidden_reasons(car(status=VehicleStatus.rented), NOW) == []
    assert hidden_reasons(car(status=VehicleStatus.maintenance), NOW) == []


GOOD = {
    "service": "self_drive",
    "group_key": "toyota-prado-7-seats",
    "pickup_place": " Utawala office ",
    "pickup_at": "2027-02-01T09:00:00+03:00",
    "return_at": "2027-02-04T09:00:00+03:00",
    "full_name": " Jane Wanjiru ",
    "phone": "0712 345 678",
}


def test_request_needs_a_return_date_except_airport_pickups():
    assert EnquiryIn(**GOOD).pickup_place == "Utawala office"
    with pytest.raises(ValidationError):
        EnquiryIn(**{**GOOD, "return_at": None})
    assert EnquiryIn(**{**GOOD, "service": "airport_pickup", "return_at": None}).return_at is None


@pytest.mark.parametrize("field,value", [("service", "taxi"), ("full_name", "J"), ("phone", "12"), ("email", "nope")])
def test_bad_request_values_are_refused(field, value):
    with pytest.raises(ValidationError):
        EnquiryIn(**{**GOOD, field: value})


def test_keys_are_random_and_only_hashes_are_compared():
    a, b = new_key(), new_key()
    assert a != b and a.startswith("rgw_") and len(a) > 40
    assert hash_key(a) != hash_key(b) and len(hash_key(a)) == 64


@pytest.fixture
def client():
    from app.core.limiter import limiter
    from app.db.database import get_db
    from app.website import router as site

    app = FastAPI()
    app.state.limiter = limiter
    app.include_router(site.router)

    class NoDb:
        def __getattr__(self, name):
            raise AssertionError("no key: the database must not be touched")

    async def no_db():
        yield NoDb()

    app.dependency_overrides[get_db] = no_db
    was = limiter.enabled
    limiter.enabled = False
    yield TestClient(app, raise_server_exceptions=False)
    limiter.enabled = was


def test_no_key_no_answer(client):
    assert client.get("/site/fleet").status_code == 401
    assert client.get("/site/fleet", headers={"X-Site-Key": "not-a-key"}).status_code == 401
    assert client.get("/site/photos/1").status_code == 401
