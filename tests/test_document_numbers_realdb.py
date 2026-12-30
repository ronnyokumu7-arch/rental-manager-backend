"""Document numbers (app/services/number_generator.py) against a real database.

3 digits a month (I202612001 ... I202612999); only an agency that passes 999 gets
more (I2026121000 ... I20261299999). The trap this guards: as text, "...999" sorts
after "...1000", so the next number after 1000 must not go back to 1000.

Needs INVOICE_TEST_DATABASE_URL, as tests/test_invoice_receipts_realdb.py (whose
made-up agencies it reuses, and removes again afterwards).
"""
import asyncio
from datetime import datetime, timezone

import pytest
from sqlalchemy import text

from tests.test_invoice_receipts_realdb import CLEAN, DAY, DB, NOW, SEED, _engine, _system, pytestmark  # noqa: F401

A = 9701


def _prefix() -> str:
    now = datetime.now(timezone.utc)
    return f"I{now.year}{now.month:02d}"


@pytest.fixture
def agency():
    asyncio.run(_system(CLEAN))
    asyncio.run(_system(SEED, s=NOW + DAY, e=NOW + 3 * DAY, due=NOW + 5 * DAY, now=NOW, earlier=NOW - DAY))
    yield
    asyncio.run(_system(CLEAN))


def _add(*counters: str) -> None:
    for counter in counters:
        asyncio.run(_system(
            "INSERT INTO invoices (tenant_id, booking_id, invoice_number, status, amount_due, amount_paid, "
            "currency_code, discount_amount, due_date, created_at) VALUES (9701, 9701, :n, 'draft', 100, 0, 'KES', 0, :now, :now)",
            n=_prefix() + counter, now=NOW,
        ))


def _next() -> str:
    from app.db.database import RlsAsyncSession
    from sqlalchemy.ext.asyncio import async_sessionmaker

    import app.models  # noqa: F401  (register every table, as the app does)
    import app.models.airport_transfer  # noqa: F401
    import app.models.document_registry  # noqa: F401
    from app.services.number_generator import generate_invoice_number

    async def run():
        engine = _engine()
        maker = async_sessionmaker(engine, class_=RlsAsyncSession, expire_on_commit=False, autoflush=False)
        async with maker() as db:
            await db.execute(text("SELECT set_config('app.is_system', 'true', true)"))
            try:
                return await generate_invoice_number(db, A)
            finally:
                await db.rollback()
                await engine.dispose()

    return asyncio.run(run())


def test_first_of_the_month_is_001(agency):
    assert _next() == _prefix() + "001"


def test_three_digits_until_999_then_more(agency):
    _add("998")
    assert _next() == _prefix() + "999"
    _add("999")
    assert _next() == _prefix() + "1000"


def test_after_1000_it_keeps_counting_not_back_to_1000(agency):
    _add("999", "1000", "1001")
    assert _next() == _prefix() + "1002"


def test_stops_at_five_digits(agency):
    _add("99999")
    assert len(_prefix() + "99999") == 12  # M-Pesa's account limit
    with pytest.raises(ValueError):
        _next()
