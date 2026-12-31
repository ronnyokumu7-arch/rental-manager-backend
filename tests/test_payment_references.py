"""One payment reference, one payment (bug 2026-12-24: a client's reported payment
and the agency's manual entry with the same reference were both counted).

Uses the close-out fixture: invoice 3 (tok-3) is booking 2's rent, 12,000 asked and
4,000 paid; invoice 4 (tok-4) is its unpaid 5,000 deposit.
Needs a THROWAWAY Postgres: see tests/_realdb.py.
"""
from decimal import Decimal

import pytest
import pytest_asyncio
from fastapi import BackgroundTasks
from sqlalchemy import text

from _realdb import requires_test_db
from test_closeout import _get, _request, _user, db  # noqa: F401  (shared fixture)

pytestmark = [pytest.mark.asyncio, requires_test_db]


@pytest_asyncio.fixture(autouse=True)
async def _notifications_table(db):  # noqa: F811
    """Confirming a payment notifies the agency; the shared fixture has no such table."""
    from app.models.notifications import Notification

    await db.run_sync(lambda s: Notification.__table__.create(s.connection(), checkfirst=True))
    await db.commit()


async def _client_reports(db, token, amount, reference):
    from app.routers.invoice.public import record_payment_public
    from app.schemas.invoice import PublicPaymentCreate

    return await record_payment_public(
        _request(), token, PublicPaymentCreate(amount=Decimal(amount), method="mpesa", reference=reference),
        BackgroundTasks(), db=db,
    )


async def _agency_records(db, invoice_id, amount, reference, method="mpesa"):
    from app.routers.invoice.payments import record_offline_payment
    from app.schemas.payment import PaymentCreate

    return await record_offline_payment(
        _request(), invoice_id, PaymentCreate(amount=Decimal(amount), method=method, reference=reference),
        db=db, current_user=_user(),
    )


async def _confirm(db, payment_id):
    from app.routers.payment.actions import confirm_payment

    return await confirm_payment(_request(), payment_id, db=db, current_user=_user())


async def _paid(db, invoice_id):
    from app.models.invoices import Invoice

    return (await _get(db, Invoice, invoice_id)).amount_paid


async def _pending_id(db, invoice_id):
    return await db.scalar(text(f"select id from payments where invoice_id={invoice_id} and status='pending'"))


async def test_client_reports_then_agency_records_the_same_reference(db):
    """The reported bug: only one of the two may ever count."""
    from app.core.errors import ConflictError

    await _client_reports(db, "tok-3", "3000", "QX1AB2CD")
    with pytest.raises(ConflictError) as err:
        await _agency_records(db, 3, "3000", " qx1 ab2cd ")   # same code, typed differently
    await db.rollback()
    assert "already reported" in err.value.response.title
    assert "Confirm that report" in err.value.response.message
    assert await _paid(db, 3) == Decimal("4000")

    await _confirm(db, await _pending_id(db, 3))                 # the right way: confirm the report
    assert await _paid(db, 3) == Decimal("7000")


async def test_agency_records_then_client_reports_the_same_reference(db):
    from app.core.errors import ConflictError

    await _agency_records(db, 3, "3000", "QX9ZZ1")
    with pytest.raises(ConflictError) as err:
        await _client_reports(db, "tok-3", "3000", "qx9zz1")
    await db.rollback()
    assert "already used" in err.value.response.title
    assert "INV" not in err.value.response.message               # no agency details on the public page
    assert await _paid(db, 3) == Decimal("7000")
    assert await _pending_id(db, 3) is None


async def test_confirm_refuses_a_report_already_counted(db):
    """Old data, or a report that slipped in before this fix: confirming must not double count."""
    from app.core.errors import ConflictError

    await _client_reports(db, "tok-3", "3000", "OLD123")
    await db.execute(text(
        "insert into payments (invoice_id, tenant_id, amount, currency_code, method, reference, status, paid_at) "
        "values (3, 1, 3000, 'KES', 'mpesa', 'OLD123', 'completed', now())"
    ))
    await db.execute(text("update invoices set amount_paid = 7000 where id = 3"))
    await db.commit()

    with pytest.raises(ConflictError) as err:
        await _confirm(db, await _pending_id(db, 3))
    await db.rollback()
    assert "already recorded" in err.value.response.title
    assert "Turn this report down" in err.value.response.message
    assert await _paid(db, 3) == Decimal("7000")


async def test_one_reference_cant_pay_two_bills(db):
    from app.core.errors import ConflictError

    await _agency_records(db, 3, "2000", "SPLIT1")
    with pytest.raises(ConflictError):
        await _agency_records(db, 4, "2000", "SPLIT1")             # the deposit bill
    await db.rollback()
    assert await _paid(db, 4) == Decimal("0")


async def test_payments_without_a_reference_are_never_blocked(db):
    await _agency_records(db, 3, "1000", None, method="manual")
    await _agency_records(db, 3, "1000", "  ", method="manual")
    assert await _paid(db, 3) == Decimal("6000")


async def test_a_rejected_report_frees_its_reference(db):
    from app.routers.payment.actions import reject_payment
    from app.schemas.payment import PaymentReject

    await _client_reports(db, "tok-3", "3000", "TYPO77")
    await reject_payment(_request(), await _pending_id(db, 3), PaymentReject(reason="Wrong amount"), db=db,
                         current_user=_user())
    await _agency_records(db, 3, "2500", "TYPO77")
    assert await _paid(db, 3) == Decimal("6500")


async def test_a_client_reports_whole_shillings(db):
    """"Ksh5,000.00" in the M-Pesa message is 5,000; a part payment with cents is refused."""
    from app.core.errors import ValidationFailedError
    from app.core.money import NO_CENTS

    with pytest.raises(ValidationFailedError) as refused:
        await _client_reports(db, "tok-3", "5000.50", "TLV4AB12CD")
    assert refused.value.response.message == NO_CENTS
    assert await _pending_id(db, 3) is None

    await _client_reports(db, "tok-3", "5000.00", "TLV4AB12CD")
    assert await _pending_id(db, 3) is not None


async def test_an_old_balance_with_cents_can_still_be_cleared(db):
    """12,000.99 asked, 4,000 paid: exactly 8,000.99 is accepted, any other cents are not."""
    from app.core.errors import ValidationFailedError

    await db.execute(text("UPDATE invoices SET amount_due = 12000.99 WHERE id = 3"))
    await db.commit()

    with pytest.raises(ValidationFailedError):
        await _client_reports(db, "tok-3", "8000.50", "TLV4AB12CD")
    await _client_reports(db, "tok-3", "8000.99", "TLV4AB12CD")
    await _confirm(db, await _pending_id(db, 3))
    assert await _paid(db, 3) == Decimal("12000.99")
