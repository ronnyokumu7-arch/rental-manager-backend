"""Partner car submissions: the pure rules (no database)."""
from datetime import date

import pytest

from app.partners.car_submissions import (
    CarSubmissionCreateIn,
    CarSubmissionUpdateIn,
    clean_plate,
    missing_items,
    plate_key,
)
from app.partners.models import PartnerCarSubmission

TODAY = date(2027, 1, 10)


def _complete(**over) -> PartnerCarSubmission:
    s = PartnerCarSubmission(
        make="Mazda", model="CX-5", year=2020, plate_number="KAA 1", current_mileage=1000, body_type="mid_suv", seats=5, rate_type="monthly",
        insurance_number="P1", insurance_expiry=date(2027, 6, 1),
        insurance_doc="/api/v1/files/tenant_1/compliance/a.pdf", inspection_doc="/api/v1/files/tenant_1/compliance/b.pdf",
    )
    for k, v in over.items():
        setattr(s, k, v)
    return s


def test_plates_are_tidied_and_compared_without_spaces():
    assert clean_plate("  kaa   123a ") == "KAA 123A"
    assert plate_key("kaa 123 a") == plate_key("KAA123A") == "KAA123A"


def test_complete_car_has_nothing_missing():
    assert missing_items(_complete(), TODAY) == []


@pytest.mark.parametrize(
    "over, expected",
    [
        ({"body_type": None}, "Body type"),
        ({"seats": None}, "Number of seats"),
        ({"rate_type": None}, "How you want to be paid"),
        ({"current_mileage": None}, "Mileage now"),
        ({"insurance_number": None}, "Insurance policy number"),
        ({"insurance_expiry": None}, "Insurance expiry date"),
        ({"insurance_expiry": TODAY}, "Insurance that hasn't expired"),
        ({"insurance_doc": None}, "Insurance document"),
        ({"inspection_doc": None}, "Inspection report"),
    ],
)
def test_each_gap_is_named(over, expected):
    assert missing_items(_complete(**over), TODAY) == [expected]


@pytest.mark.parametrize(
    "extra",
    [{"status": "approved"}, {"vehicle_id": 1}, {"agency_note": "x"}, {"partner_id": 2}, {"logbook_doc": "x"}],
)
def test_partner_can_never_send_agency_fields(extra):
    with pytest.raises(Exception):
        CarSubmissionCreateIn(make="A", model="B", year=2020, plate_number="KAA 1", **extra)
    with pytest.raises(Exception):
        CarSubmissionUpdateIn(**extra)


def test_year_and_mileage_bounds():
    with pytest.raises(Exception):
        CarSubmissionCreateIn(make="A", model="B", year=1970, plate_number="KAA 1")
    with pytest.raises(Exception):
        CarSubmissionUpdateIn(current_mileage=-1)
