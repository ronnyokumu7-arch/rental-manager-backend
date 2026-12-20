"""A client's own driver whose licence has expired must not crash responses.

Input rules (licence must expire in the future) apply when data is saved.
Sending stored data back out must never re-apply them: dates pass over
time, and one expired licence used to break bookings, dashboard and clients.
"""
from datetime import date, timedelta

import pytest
from pydantic import ValidationError

from app.schemas.client import ClientDriverBlock, ClientOut


def _client_with_driver(dl_expiry: date) -> ClientOut:
    return ClientOut(
        id=1,
        tenant_id=1,
        first_name="Test",
        last_name="Client",
        driving_arrangement="own_driver",
        driver_full_name="Jane Driver",
        driver_phone="0712345678",
        driver_id_number="ID1234",
        driver_dl_number="DL1234",
        driver_dl_expiry=dl_expiry,
        driver_dl_issued_date=date(2020, 1, 1),
    )


@pytest.mark.parametrize("days_ago", [0, 1, 365])
def test_expired_driver_licence_still_serialises(days_ago):
    expiry = date.today() - timedelta(days=days_ago)
    data = _client_with_driver(expiry).model_dump(mode="json")
    assert data["driver"]["dl_expiry"] == expiry.isoformat()
    assert data["driver"]["full_name"] == "Jane Driver"
    # Raw driver columns stay hidden; only the driver block is sent.
    assert "driver_dl_expiry" not in data


def test_driver_block_input_still_rejects_expired_licence():
    with pytest.raises(ValidationError):
        ClientDriverBlock(
            full_name="Jane Driver",
            phone="0712345678",
            id_number="ID1234",
            dl_number="DL1234",
            dl_expiry=date.today(),
        )
