"""The quotation sales journey (user decisions 2027-01-01):
- a quotation never becomes a booking by itself: accepting it notifies the agency,
  and sending details only fills in the client; staff book it the usual way and
  link the booking back (it then leaves the Quotations panel);
- the client sees the make and model "or similar", never the plate;
- once accepted, the link lasts until the pickup; unbooked quotes expire when
  their link ends and are deleted 7 days later, with the Invited person they
  made (unless sent a newer link); a booked quote is never deleted.
Needs a THROWAWAY Postgres: see tests/_realdb.py.
"""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace

import pytest
import pytest_asyncio
from fastapi import Request
from sqlalchemy import select

from _realdb import fresh_database, requires_test_db

pytestmark = [pytest.mark.asyncio, requires_test_db]
NOW = datetime.now(timezone.utc)


def _request() -> Request:
    return Request({"type": "http", "method": "POST", "path": "/", "headers": [], "client": ("127.0.0.1", 1)})


def _user():
    from app.models.users import UserRole

    return SimpleNamespace(id=100, role=UserRole.tenant_admin, tenant_id=1, is_tenant_owner=True,
                           full_name="Mary Admin")


@pytest_asyncio.fixture
async def db(monkeypatch):
    import app.models.airport_transfer  # noqa: F401  (Booking refers to it by name)
    from app.routers import client_invites, quotations as quote_router
    from app.services import booking_lifecycle, quotations

    async def no_cache(*_a, **_kw):
        return None

    for mod in (booking_lifecycle, quotations, quote_router, client_invites):
        for name in ("invalidate_booking_cache", "invalidate_vehicle_cache", "invalidate_invoice_cache",
                     "invalidate_contract_cache", "invalidate_client_cache"):
            if hasattr(mod, name):
                monkeypatch.setattr(mod, name, no_cache)

    tables = ["tenants", "users", "clients", "client_invites", "document_registry", "quotations", "vehicles",
              "drivers", "bookings", "invoices", "payments", "refunds", "activity_logs", "contracts",
              "contract_versions", "contract_originals", "tenant_profiles", "partner_time_off",
              "tenant_policies", "notifications"]
    async with fresh_database(tables, autoflush=False) as (session, _engine):
        from app.models.clients import Client, ClientStatus
        from app.models.tenants import Tenant
        from app.models.users import User, UserRole
        from app.models.vehicles import Vehicle, VehicleStatus

        session.add(Tenant(id=1, name="Agency 1", email="agency1@example.test"))
        await session.commit()
        session.add(User(id=100, tenant_id=1, full_name="Mary Admin", email="mary@example.test",
                         password_hash="x", role=UserRole.tenant_admin))
        # Jane is on file but her details are not approved yet.
        session.add(Client(tenant_id=1, status=ClientStatus.pending, first_name="Jane", last_name="Wanjiru",
                           full_name="Jane Wanjiru", phone="+254700000001", id_type="national_id", id_number="ID1"))
        session.add(Vehicle(id=1, tenant_id=1, make="Toyota", model="Axio", year=2018, plate_number="KAA 001A",
                            daily_rate=Decimal("3000"), status=VehicleStatus.available, is_archived=False))
        await session.commit()
        yield session


async def _quote(db, token, *, phone="+254788000111", name="Lucy Otieno", client_id=None,
                 status="sent", ends_in=timedelta(days=30)):
    from app.models.quotations import Quotation, QuotationStatus

    db.add(Quotation(tenant_id=1, vehicle_id=1, client_id=client_id, quotation_number=f"Q-{token}",
                     share_token=token, status=QuotationStatus(status), share_token_expires_at=NOW + ends_in,
                     client_name=name, client_phone=phone, pickup_at=NOW + timedelta(days=3),
                     scheduled_return_at=NOW + timedelta(days=5), daily_rate=3000, amount_due=5500,
                     discount_amount=500))
    await db.commit()


async def _get_quote(db, token):
    from app.models.quotations import Quotation

    db.expire_all()
    return (await db.execute(select(Quotation).where(Quotation.share_token == token))).scalars().first()


async def _accept(db, token):
    from app.routers import quotations

    try:  # the page view afterwards may need more than these tables; the accept has committed
        await quotations.accept_public_quotation.__wrapped__(request=_request(), token=token, db=db)
    except Exception:
        await db.rollback()


async def _send_details(db, token):
    from app.routers import client_invites
    from app.schemas.client_invite import ClientIntakeCreate

    return await client_invites.submit_invite.__wrapped__(
        request=_request(), token=token, db=db,
        payload=ClientIntakeCreate(first_name="Lucy", last_name="Otieno", phone="0788 000 111",
                                   id_type="national_id", id_number="30999888"))


async def _bookings(db):
    from app.models.bookings import Booking

    db.expire_all()
    return (await db.execute(select(Booking))).scalars().all()


async def _booking(db, client_id):
    from app.models.bookings import Booking, BookingStatus

    start = NOW + timedelta(days=3)
    b = Booking(booking_number="B1", tenant_id=1, client_id=client_id, vehicle_id=1, status=BookingStatus.pending,
                service_type="selfdrive", start_date=start, pickup_at=start, end_date=start + timedelta(days=2),
                scheduled_return_at=start + timedelta(days=2), daily_rate=Decimal("3000"), billable_days=2,
                total_amount=Decimal("6000"), computed_total=Decimal("6000"))
    db.add(b)
    await db.commit()
    return b.id


async def _jane(db):
    from app.models.clients import Client

    return (await db.execute(select(Client.id).where(Client.phone == "+254700000001"))).scalar()


async def test_accepting_notifies_the_agency_and_books_nothing(db):
    from app.models.notifications import Notification
    from app.models.tenants import Tenant

    (await db.execute(select(Tenant).where(Tenant.id == 1))).scalars().first().owner_id = 100
    await db.commit()
    await _quote(db, "q1")
    await _accept(db, "q1")
    assert await _bookings(db) == []
    quote = await _get_quote(db, "q1")
    assert quote.status.value == "accepted"
    assert quote.share_token_expires_at == quote.pickup_at  # the link now lasts until the pickup
    [note] = (await db.execute(select(Notification))).scalars().all()
    assert note.user_id == 100 and note.title == "Quote accepted" and "Q-q1" in note.message


async def test_sending_details_fills_in_the_client_but_books_nothing(db):
    await _quote(db, "q2")
    await _accept(db, "q2")
    client = await _send_details(db, "q2")
    client_id = client.id
    assert await _bookings(db) == []
    quote = await _get_quote(db, "q2")
    assert quote.client_id == client_id and quote.booking_id is None


async def test_the_client_never_sees_the_plate(db):
    from app.routers import quotations

    await _quote(db, "q3")
    view = await quotations.view_public_quotation.__wrapped__(request=_request(), token="q3", db=db)
    assert view.vehicle_name == "Toyota Axio"
    assert "KAA" not in view.model_dump_json()


async def test_staff_link_the_booking_they_made(db):
    from app.core.errors import BadRequestError
    from app.routers import quotations
    from app.schemas.quotation import QuotationBooked

    jane = await _jane(db)
    await _quote(db, "q4", phone="+254700000001", name="Jane Wanjiru", client_id=jane)
    await _quote(db, "q4b", phone="+254700000001", name="Jane Wanjiru", client_id=jane)
    await _accept(db, "q4")
    booking_id = await _booking(db, jane)
    q4 = (await _get_quote(db, "q4")).id
    out = await quotations.mark_booked_route.__wrapped__(
        request=_request(), quotation_id=q4, payload=QuotationBooked(booking_id=booking_id), db=db,
        current_user=_user())
    assert out.booking_id == booking_id
    assert out.share_token_expires_at > NOW + timedelta(days=80)  # the page now leads to the booking's documents
    q4b = (await _get_quote(db, "q4b")).id
    with pytest.raises(BadRequestError):  # one booking, one quote
        await quotations.mark_booked_route.__wrapped__(
            request=_request(), quotation_id=q4b, payload=QuotationBooked(booking_id=booking_id), db=db,
            current_user=_user())


async def test_unbooked_quotes_expire_when_the_link_ends(db):
    from app.services.quotations import expire_quotations

    await _quote(db, "sent-old", ends_in=-timedelta(hours=1))
    await _quote(db, "accepted-old", status="accepted", ends_in=-timedelta(hours=1))
    await _quote(db, "sent-live")
    assert await expire_quotations(db, datetime.now(timezone.utc)) == 2
    await db.commit()
    assert (await _get_quote(db, "sent-old")).status.value == "expired"
    assert (await _get_quote(db, "accepted-old")).status.value == "expired"
    assert (await _get_quote(db, "sent-live")).status.value == "sent"


async def test_closed_quotes_and_their_invited_person_are_deleted_7_days_after_the_link_ends(db):
    from app.models.client_invite import ClientInvite
    from app.models.clients import Client
    from app.services.quotations import purge_closed_quotations

    # Accepted, never booked: the person is Invited; the link then ended 8 days ago.
    await _quote(db, "gone")
    await _accept(db, "gone")
    quote = await _get_quote(db, "gone")
    link = (await db.execute(select(ClientInvite).where(ClientInvite.token == "gone"))).scalars().first()
    person_id = link.client_id
    person = (await db.execute(select(Client).where(Client.id == person_id))).scalars().first()
    quote.status, quote.share_token_expires_at = quote.status.__class__.expired, NOW - timedelta(days=8)
    person.invite_expires_at = NOW - timedelta(days=8)
    await _quote(db, "recent", status="expired", ends_in=-timedelta(days=6))
    await db.commit()

    assert await purge_closed_quotations(db, datetime.now(timezone.utc)) == 1
    await db.commit()
    assert await _get_quote(db, "gone") is None
    assert await _get_quote(db, "recent") is not None
    db.expire_all()
    assert (await db.execute(select(Client).where(Client.id == person_id))).scalars().first() is None


async def test_deleting_a_quote_keeps_a_person_who_was_sent_a_newer_link(db):
    from app.models.clients import Client
    from app.models.client_invite import ClientInvite
    from app.services.quotations import delete_quotation

    await _quote(db, "q5")
    await _accept(db, "q5")
    link = (await db.execute(select(ClientInvite).where(ClientInvite.token == "q5"))).scalars().first()
    person_id = link.client_id
    person = (await db.execute(select(Client).where(Client.id == person_id))).scalars().first()
    person.invite_expires_at = NOW + timedelta(days=60)  # a New link, later than the quote's
    await db.commit()

    await delete_quotation(db, await _get_quote(db, "q5"))
    await db.commit()
    assert await _get_quote(db, "q5") is None
    db.expire_all()
    assert (await db.execute(select(Client).where(Client.id == person_id))).scalars().first() is not None


async def test_a_booked_quote_is_never_deleted(db):
    from app.core.errors import BadRequestError
    from app.routers import quotations
    from app.services.quotations import mark_quotation_booked, purge_closed_quotations

    jane = await _jane(db)
    await _quote(db, "q6", client_id=jane)
    booking_id = await _booking(db, jane)
    await mark_quotation_booked(db, await _get_quote(db, "q6"), booking_id)
    await db.commit()
    quote_id = (await _get_quote(db, "q6")).id
    with pytest.raises(BadRequestError):
        await quotations.delete_quotation_route.__wrapped__(
            request=_request(), quotation_id=quote_id, db=db, current_user=_user())
    await db.rollback()
    quote = await _get_quote(db, "q6")
    quote.status, quote.share_token_expires_at = quote.status.__class__.expired, NOW - timedelta(days=30)
    await db.commit()
    assert await purge_closed_quotations(db, datetime.now(timezone.utc)) == 0


async def test_the_booking_keeps_the_quoted_price(db):
    from app.models.invoices import Invoice, InvoiceStatus
    from app.services.quotations import mark_quotation_booked

    jane = await _jane(db)
    await _quote(db, "q7", client_id=jane)  # quoted 5,500 (6,000 less 500)
    booking_id = await _booking(db, jane)  # the car's own price: 6,000
    db.add(Invoice(tenant_id=1, booking_id=booking_id, invoice_number="INV7", status=InvoiceStatus.draft,
                   doc_type="invoice", invoice_kind="booking", amount_due=Decimal("6000"), amount_paid=0,
                   due_date=NOW + timedelta(days=3)))
    await db.commit()
    await mark_quotation_booked(db, await _get_quote(db, "q7"), booking_id)
    await db.commit()
    db.expire_all()
    invoice = (await db.execute(select(Invoice).where(Invoice.booking_id == booking_id))).scalars().first()
    assert invoice.amount_due == Decimal("5500") and invoice.discount_amount == Decimal("500")
    assert invoice.discount_reason == "Quotation Q-q7"
