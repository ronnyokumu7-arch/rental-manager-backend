"""Partner time off: the date rules (pure functions, no database)."""
from datetime import date, datetime, timedelta, timezone

import pytest

from app.core.errors import BadRequestError
from app.core.timeutils import PLATFORM_TZ
from app.partners.portal.schemas import PortalTimeOffIn
from app.partners.time_off import MAX_DAYS, booking_days, check_request_dates, day_window, range_label

TODAY = date(2027, 1, 10)


def test_valid_request_passes():
    check_request_dates(TODAY, TODAY, TODAY)
    check_request_dates(TODAY + timedelta(days=5), TODAY + timedelta(days=5 + MAX_DAYS - 1), TODAY)


@pytest.mark.parametrize(
    "starts, ends",
    [
        (TODAY - timedelta(days=1), TODAY),                      # in the past
        (TODAY + timedelta(days=3), TODAY + timedelta(days=2)),  # ends before it starts
        (TODAY, TODAY + timedelta(days=MAX_DAYS)),               # one day too long
        (TODAY + timedelta(days=366), TODAY + timedelta(days=367)),  # too far ahead
    ],
)
def test_bad_requests_refused(starts, ends):
    with pytest.raises(BadRequestError):
        check_request_dates(starts, ends, TODAY)


def test_booking_days_use_local_time():
    # 22:30 UTC on the 9th is 01:30 on the 10th in Nairobi.
    pickup = datetime(2027, 1, 9, 22, 30, tzinfo=timezone.utc)
    ret = datetime(2027, 1, 12, 9, 0, tzinfo=PLATFORM_TZ)
    assert booking_days(pickup, ret) == (date(2027, 1, 10), date(2027, 1, 12))


def test_return_at_midnight_does_not_touch_next_day():
    pickup = datetime(2027, 1, 10, 10, 0, tzinfo=PLATFORM_TZ)
    ret = datetime(2027, 1, 12, 0, 0, tzinfo=PLATFORM_TZ)
    assert booking_days(pickup, ret) == (date(2027, 1, 10), date(2027, 1, 11))


def test_booking_days_accept_plain_dates_and_naive_times():
    assert booking_days(date(2027, 1, 10), date(2027, 1, 12)) == (date(2027, 1, 10), date(2027, 1, 11))
    assert booking_days(datetime(2027, 1, 10, 8), datetime(2027, 1, 10, 9)) == (date(2027, 1, 10), date(2027, 1, 10))


def test_day_window_covers_whole_days():
    start, end = day_window(date(2027, 1, 10), date(2027, 1, 11))
    assert start == datetime(2027, 1, 10, tzinfo=PLATFORM_TZ)
    assert end == datetime(2027, 1, 12, tzinfo=PLATFORM_TZ)


def test_range_label():
    assert range_label(date(2027, 1, 10), date(2027, 1, 10)) == "10 Jan 2027"
    assert range_label(date(2027, 1, 10), date(2027, 2, 1)) == "10 Jan 2027 to 1 Feb 2027"


@pytest.mark.parametrize("extra", [{"status": "approved"}, {"partner_id": 2}, {"agency_note": "x"}])
def test_request_schema_refuses_extra_fields(extra):
    with pytest.raises(Exception):
        PortalTimeOffIn(vehicle_id=1, kind="personal", starts_on=TODAY, ends_on=TODAY, **extra)
