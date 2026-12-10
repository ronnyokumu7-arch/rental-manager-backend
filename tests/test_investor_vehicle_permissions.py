import pytest

from app.core.errors import BadRequestError
from app.models.users import User, UserRole
from app.models.vehicles import Vehicle
from app.routers.vehicle.lifecycle import _require_agency_controls_investor_vehicle
from app.routers.vehicle.management import _validate_investor_vehicle_update_fields


def test_agency_cannot_change_investor_vehicle_identity():
    agency_user = User(role=UserRole.tenant_admin)

    with pytest.raises(BadRequestError):
        _validate_investor_vehicle_update_fields(
            agency_user,
            {"plate_number": "KAA 123A"},
        )


def test_agency_can_update_investor_vehicle_operations():
    agency_user = User(role=UserRole.tenant_admin)

    _validate_investor_vehicle_update_fields(
        agency_user,
        {"daily_rate": 5000, "current_mileage": 12000},
    )


def test_investor_cannot_change_agency_pricing_or_operational_status():
    investor = User(role=UserRole.investor)
    vehicle = Vehicle(owner_id=9)

    with pytest.raises(BadRequestError):
        _validate_investor_vehicle_update_fields(investor, {"daily_rate": 5000})

    with pytest.raises(BadRequestError):
        _require_agency_controls_investor_vehicle(vehicle, investor)
