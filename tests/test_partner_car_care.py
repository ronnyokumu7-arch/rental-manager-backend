"""Pure helpers behind the partner's car page."""
from datetime import date, datetime, timezone

import pytest
from pydantic import ValidationError

from app.partners.portal.schemas import PortalCarUpdateIn
from app.partners.portal.wording import clean_features, insurance_status, service_status

TODAY = date(2026, 12, 21)


@pytest.mark.parametrize(
    "mileage,mark,expected",
    [(50000, None, "unknown"), (50000, 0, "unknown"), (52000, 52000, "due"), (53000, 52000, "due"),
     (51000, 52000, "soon"), (50999, 52000, "ok"), (None, 500, "soon")],
)
def test_service_status(mileage, mark, expected):
    assert service_status(mileage, mark) == expected


@pytest.mark.parametrize(
    "expiry,expected",
    [(None, "missing"), (date(2026, 12, 20), "expired"), (date(2026, 12, 21), "expiring"),
     (date(2027, 1, 20), "expiring"), (date(2027, 1, 21), "ok"),
     (datetime(2026, 12, 20, 23, 0, tzinfo=timezone.utc), "expired")],
)
def test_insurance_status(expiry, expected):
    assert insurance_status(expiry, TODAY) == expected


def test_clean_features_trims_dedupes_and_caps():
    assert clean_features([" Spare  wheel ", "spare WHEEL", "", "Car jack"]) == ["Spare wheel", "Car jack"]
    assert clean_features(["x" * 100]) == ["x" * 60]
    assert len(clean_features([f"f{i}" for i in range(50)])) == 30
    assert clean_features(None) == []


@pytest.mark.parametrize("field", ["daily_rate", "plate_number", "make", "status", "partner_id", "current_mileage", "notes"])
def test_partner_update_refuses_agency_fields(field):
    with pytest.raises(ValidationError):
        PortalCarUpdateIn(**{field: 1})
