"""Body type and seats: one list everywhere, required for new cars, never cleared."""
import importlib.util
from pathlib import Path
from typing import get_args

import pytest
from pydantic import ValidationError

from app.models.vehicles import BODY_TYPES, MAX_SEATS
from app.schemas.vehicle import BodyType, VehicleCreate, VehicleUpdate

BASE = dict(make="Toyota", model="Axio", year=2018, plate_number="kaa 001a", daily_rate="3000")


def _migration():
    path = next(Path(__file__).parents[1].glob("alembic/versions/f2b8d6c4a917_*.py"))
    spec = importlib.util.spec_from_file_location("m", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_one_list_everywhere():
    m = _migration()
    assert tuple(get_args(BodyType)) == BODY_TYPES == m.BODY_TYPES
    assert MAX_SEATS == m.MAX_SEATS


def test_new_cars_need_body_type_and_seats():
    with pytest.raises(ValidationError):
        VehicleCreate(**BASE)
    with pytest.raises(ValidationError):
        VehicleCreate(**BASE, body_type="sedan")
    with pytest.raises(ValidationError):
        VehicleCreate(**BASE, body_type="lorry", seats=5)
    with pytest.raises(ValidationError):
        VehicleCreate(**BASE, body_type="sedan", seats=0)
    car = VehicleCreate(**BASE, body_type="mid_suv", seats=5)
    assert (car.body_type, car.seats) == ("mid_suv", 5)


def test_update_can_set_but_not_clear():
    assert VehicleUpdate(body_type="van", seats=14).model_dump(exclude_unset=True) == {"body_type": "van", "seats": 14}
    assert "body_type" not in VehicleUpdate(daily_rate="100").model_dump(exclude_unset=True)
    with pytest.raises(ValidationError):
        VehicleUpdate(body_type=None)
    with pytest.raises(ValidationError):
        VehicleUpdate(seats=None)
