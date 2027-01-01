"""Invited clients (user decision 2027-01-01): "Invite client" takes a first
name, last name and phone and makes an "Invited" client row at once; the
person's link fills in that same row. Invited rows only show on the Clients
page, can't be booked, vetted or archived, can get a new link (with the name
and phone corrected) or be deleted for good, and go by themselves 7 days after
their link expires. Old links from the Invites tab are removed.
Needs a THROWAWAY Postgres: see tests/_realdb.py.
"""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
import pytest_asyncio
from fastapi import Request
from sqlalchemy import func, select

from _realdb import fresh_database, requires_test_db

pytestmark = requires_test_db
NOW = datetime.now(timezone.utc)


def _request(path="/") -> Request:
    return Request({"type": "http", "method": "POST", "path": path, "headers": [], "client": ("127.0.0.1", 1)})


def _staff():
    from app.models.users import UserRole

    return SimpleNamespace(id=100, role=UserRole.tenant_admin, tenant_id=1, is_tenant_owner=False, full_name="Mary Admin")


def _invite_body(first="grace", last="Njeri", phone="0712 345 678", ttl=7):
    from app.schemas.client_invite import ClientInviteCreate

    return ClientInviteCreate(ttl_days=ttl, first_name=first, last_name=last, phone=phone)


@pytest_asyncio.fixture
async def db():
    import app.models.airport_transfer  # noqa: F401  (Booking refers to it by name)

    tables = ["tenants", "users", "clients", "client_invites", "drivers", "document_registry", "quotations",
              "tenant_profiles", "vehicles"]
    async with fresh_database(tables, autoflush=False) as (session, _engine):
        from app.models.clients import Client, ClientStatus
        from app.models.tenants import Tenant
        from app.models.users import User, UserRole

        session.add(Tenant(id=1, name="Agency 1", email="agency1@example.test"))
        session.add(Tenant(id=2, name="Agency 2", email="agency2@example.test"))
        await session.commit()
        session.add(User(id=100, tenant_id=1, full_name="Mary Admin", email="mary@example.test",
                         password_hash="x", role=UserRole.tenant_admin))
        session.add(Client(tenant_id=1, status=ClientStatus.active, first_name="Jane", last_name="Wanjiru",
                           full_name="Jane Wanjiru", phone="+254700000001", id_type="national_id", id_number="ID1"))
        await session.commit()
        yield session


async def _invite(db, **kw):
    from app.routers import client_invites

    return await client_invites.create_invite.__wrapped__(
        request=_request(), payload=_invite_body(**kw), db=db, current_user=_staff())


async def _client(db, client_id):
    from app.models.clients import Client

    db.expire_all()
    return (await db.execute(select(Client).where(Client.id == client_id))).scalars().first()


async def _jane(db):
    from app.models.clients import Client

    return (await db.execute(select(Client.id).where(Client.phone == "+254700000001"))).scalar()


async def _list(db, include_invited):
    from app.routers.client import management

    page = await management.list_clients.__wrapped__(
        request=_request(), page=1, page_size=50, db=db, current_user=_staff(),
        scope=SimpleNamespace(tenant_id=1), include_invited=include_invited)
    return [c["id"] if isinstance(c, dict) else c.id for c in page.items]


@pytest.mark.asyncio
async def test_invite_makes_an_invited_row_that_only_the_clients_page_lists(db):
    invite = await _invite(db)
    expires_at = invite.expires_at
    row = await _client(db, invite.client_id)
    assert row.is_invited and row.status.value == "pending"
    assert (row.first_name, row.last_name, row.full_name) == ("Grace", "Njeri", "Grace Njeri")
    assert row.phone == "+254712345678"
    assert row.invite_expires_at == expires_at
    assert row.id in await _list(db, include_invited=True)
    # Bookings, search and the dashboard read the default list: no Invited rows.
    assert row.id not in await _list(db, include_invited=False)


@pytest.mark.asyncio
async def test_invite_refuses_a_phone_already_on_file(db):
    from app.core.errors import ConflictError

    with pytest.raises(ConflictError):
        await _invite(db, phone="0700 000 001")


@pytest.mark.asyncio
async def test_invite_needs_first_name_last_name_and_phone():
    from pydantic import ValidationError

    from app.schemas.client_invite import ClientInviteCreate

    for missing in ("first_name", "last_name", "phone"):
        body = {"first_name": "Grace", "last_name": "Njeri", "phone": "0712345678"}
        body.pop(missing)
        with pytest.raises(ValidationError):
            ClientInviteCreate(**body)
    with pytest.raises(ValidationError):
        ClientInviteCreate(first_name="  ", last_name="Njeri", phone="0712345678")


@pytest.mark.asyncio
async def test_link_starts_the_form_with_the_name_and_phone(db):
    from app.routers import client_invites

    invite = await _invite(db)
    preview = await client_invites.preview_invite.__wrapped__(request=_request(), token=invite.token, db=db)
    assert (preview.first_name, preview.last_name, preview.phone) == ("Grace", "Njeri", "+254712345678")


@pytest.mark.asyncio
async def test_filling_the_link_fills_the_same_row(db):
    from app.models.client_invite import ClientInvite, ClientInviteStatus
    from app.models.clients import Client
    from app.routers import client_invites
    from app.schemas.client_invite import ClientIntakeCreate

    invite = await _invite(db)
    client_id, invite_id, token = invite.client_id, invite.id, invite.token
    before = (await db.execute(select(func.count()).select_from(Client))).scalar()
    # The person corrects their name and uses another number.
    out = await client_invites.submit_invite.__wrapped__(
        request=_request(), token=token, db=db,
        payload=ClientIntakeCreate(first_name="Grace", last_name="Wambui Njeri", phone="0722 000 333",
                                   id_type="national_id", id_number="30111222", email="grace@example.com"))
    assert out.id == client_id
    assert (await db.execute(select(func.count()).select_from(Client))).scalar() == before
    row = await _client(db, client_id)
    assert not row.is_invited and row.invite_expires_at is None
    assert row.full_name == "Grace Wambui Njeri" and row.phone == "+254722000333"
    assert row.id_number == "30111222" and row.status.value == "pending"
    link = (await db.execute(select(ClientInvite).where(ClientInvite.id == invite_id))).scalars().first()
    assert link.status == ClientInviteStatus.accepted and link.accepted_client_id == row.id
    assert row.id in await _list(db, include_invited=False)


@pytest.mark.asyncio
async def test_new_link_updates_name_and_phone_and_stops_the_old_link(db):
    from app.core.errors import GoneError
    from app.routers import client_invites

    old = await _invite(db, ttl=1)
    new = await client_invites.renew_client_invite.__wrapped__(
        request=_request(), client_id=old.client_id, db=db, current_user=_staff(),
        payload=_invite_body(first="Peter", last="Kamau", phone="0733 444 555", ttl=14))
    assert new.client_id == old.client_id and new.token != old.token
    new_token, new_expiry, old_token = new.token, new.expires_at, old.token
    row = await _client(db, old.client_id)
    assert (row.full_name, row.phone, row.is_invited) == ("Peter Kamau", "+254733444555", True)
    assert row.invite_expires_at == new_expiry
    with pytest.raises(GoneError):
        await client_invites.preview_invite.__wrapped__(request=_request(), token=old_token, db=db)
    current = await client_invites.get_client_invite.__wrapped__(
        request=_request(), client_id=row.id, db=db, current_user=_staff())
    assert current.token == new_token


@pytest.mark.asyncio
async def test_new_link_refuses_another_clients_phone(db):
    from app.core.errors import ConflictError
    from app.routers import client_invites

    invite = await _invite(db)
    with pytest.raises(ConflictError):
        await client_invites.renew_client_invite.__wrapped__(
            request=_request(), client_id=invite.client_id, db=db, current_user=_staff(),
            payload=_invite_body(phone="0700 000 001"))


@pytest.mark.asyncio
async def test_invited_row_deletes_for_good_without_archiving(db):
    from app.models.client_invite import ClientInvite
    from app.routers.client import management

    invite = await _invite(db)
    await management.delete_client.__wrapped__(
        request=_request(), client_id=invite.client_id, db=db, current_user=_staff())
    assert await _client(db, invite.client_id) is None
    assert (await db.execute(select(ClientInvite).where(ClientInvite.id == invite.id))).scalars().first() is None


@pytest.mark.asyncio
async def test_onboarded_clients_still_need_archiving_before_delete(db):
    from app.core.errors import BadRequestError
    from app.routers.client import management

    jane = await _jane(db)
    with pytest.raises(BadRequestError):
        await management.delete_client.__wrapped__(request=_request(), client_id=jane, db=db, current_user=_staff())
    assert await _client(db, jane) is not None


@pytest.mark.asyncio
async def test_invited_row_cannot_be_archived_or_vetted(db):
    from app.core.errors import BadRequestError
    from app.routers import client_vetting
    from app.routers.client import management

    invite = await _invite(db)
    with pytest.raises(BadRequestError):
        await management.archive_client.__wrapped__(
            request=_request(), client_id=invite.client_id, db=db, current_user=_staff())
    with pytest.raises(BadRequestError):
        await client_vetting.start_client_verification.__wrapped__(
            request=_request(), client_id=invite.client_id, db=db, current_user=_staff(),
            scope=SimpleNamespace(tenant_id=1))


@pytest.mark.asyncio
async def test_daily_clean_up(db):
    from app.models.client_invite import ClientInvite, ClientInviteStatus
    from app.models.clients import Client
    from app.models.quotations import Quotation
    from app.services.invited_clients import purge_invites

    gone = await _invite(db, first="Old", phone="0711 000 001")
    kept = await _invite(db, first="Recent", phone="0711 000 002")
    gone_id, kept_id, kept_token = gone.client_id, kept.client_id, kept.token
    rows = {r.id: r for r in (await db.execute(select(Client).where(Client.is_invited.is_(True)))).scalars()}
    rows[gone_id].invite_expires_at = NOW - timedelta(days=8)   # expired 8 days ago → goes
    rows[kept_id].invite_expires_at = NOW - timedelta(days=6)   # 6 days ago → still counting down
    # Links from the old Invites tab (no row), one from an accepted quotation, one already used.
    legacy = ClientInvite(tenant_id=1, token="legacy", status=ClientInviteStatus.pending, expires_at=NOW + timedelta(days=3))
    legacy_revoked = ClientInvite(tenant_id=2, token="legacy2", status=ClientInviteStatus.revoked, expires_at=NOW)
    quote_link = ClientInvite(tenant_id=1, token="quote-token", status=ClientInviteStatus.pending,
                              expires_at=NOW + timedelta(days=60))
    used = ClientInvite(tenant_id=1, token="used", status=ClientInviteStatus.accepted, expires_at=NOW,
                        accepted_client_id=await _jane(db))
    db.add_all([legacy, legacy_revoked, quote_link, used])
    await db.commit()
    from app.models.vehicles import Vehicle

    db.add(Vehicle(id=1, tenant_id=1, make="Toyota", model="Axio", year=2018, plate_number="KAA 001A"))
    await db.commit()
    db.add(Quotation(tenant_id=1, vehicle_id=1, quotation_number="Q1", share_token="quote-token",
                     share_token_expires_at=NOW + timedelta(days=60), client_name="Lead", client_phone="+254799000000",
                     pickup_at=NOW, scheduled_return_at=NOW + timedelta(days=2), daily_rate=1000, amount_due=2000))
    await db.commit()

    assert await purge_invites(db, now=NOW) == (1, 2)
    assert await _client(db, gone_id) is None
    assert await _client(db, kept_id) is not None
    left = set((await db.execute(select(ClientInvite.token))).scalars())
    assert left == {kept_token, "quote-token", "used"}


# ── Accepted quotations (gap fix 2027-01-01) ────────────────────────────────

async def _quote(db, phone="+254788000111", token="quote-tok", name="Lucy Akinyi Otieno"):
    from app.models.quotations import Quotation, QuotationStatus
    from app.models.vehicles import Vehicle

    if not (await db.execute(select(Vehicle).where(Vehicle.id == 1))).scalars().first():
        db.add(Vehicle(id=1, tenant_id=1, make="Toyota", model="Axio", year=2018, plate_number="KAA 001A"))
        await db.commit()
    db.add(Quotation(tenant_id=1, vehicle_id=1, quotation_number=f"Q-{token}", share_token=token,
                     status=QuotationStatus.sent, share_token_expires_at=NOW + timedelta(days=30),
                     client_name=name, client_phone=phone, pickup_at=NOW + timedelta(days=3),
                     scheduled_return_at=NOW + timedelta(days=5), daily_rate=1000, amount_due=2000))
    await db.commit()


async def _accept(db, token):
    from app.routers import quotations

    # Accepting commits first; only the page view it returns afterwards needs
    # tables this test doesn't make, so an error there is ignored. The checks
    # below read what the acceptance saved.
    try:
        await quotations.accept_public_quotation.__wrapped__(request=_request(), token=token, db=db)
    except Exception:
        await db.rollback()


@pytest.mark.asyncio
async def test_accepted_quote_shows_the_person_as_invited(db):
    from app.models.client_invite import ClientInvite

    await _quote(db)
    await _accept(db, "quote-tok")
    db.expire_all()
    link = (await db.execute(select(ClientInvite).where(ClientInvite.token == "quote-tok"))).scalars().first()
    assert link is not None and link.client_id is not None
    row = await _client(db, link.client_id)
    assert row.is_invited and (row.first_name, row.last_name) == ("Lucy", "Akinyi Otieno")
    assert row.phone == "+254788000111"
    assert row.id in await _list(db, include_invited=True)


@pytest.mark.asyncio
async def test_accepted_quote_for_a_known_phone_makes_no_row(db):
    from app.models.client_invite import ClientInvite
    from app.models.clients import Client

    before = (await db.execute(select(func.count()).select_from(Client))).scalar()
    await _quote(db, phone="+254700000001")  # Jane's number
    await _accept(db, "quote-tok")
    db.expire_all()
    link = (await db.execute(select(ClientInvite).where(ClientInvite.token == "quote-tok"))).scalars().first()
    assert link is not None and link.client_id is None
    assert (await db.execute(select(func.count()).select_from(Client))).scalar() == before


@pytest.mark.asyncio
async def test_new_link_keeps_the_quote_connected(db):
    from app.models.client_invite import ClientInvite
    from app.models.quotations import Quotation
    from app.routers import client_invites
    from app.schemas.client_invite import ClientIntakeCreate

    await _quote(db)
    await _accept(db, "quote-tok")
    db.expire_all()
    client_id = (await db.execute(select(ClientInvite.client_id).where(ClientInvite.token == "quote-tok"))).scalar()
    new = await client_invites.renew_client_invite.__wrapped__(
        request=_request(), client_id=client_id, db=db, current_user=_staff(),
        payload=_invite_body(first="Lucy", last="Otieno", phone="0788 000 111"))
    new_token = new.token
    await client_invites.submit_invite.__wrapped__(
        request=_request(), token=new_token, db=db,
        payload=ClientIntakeCreate(first_name="Lucy", last_name="Otieno", phone="0788 000 111",
                                   id_type="national_id", id_number="30999888"))
    db.expire_all()
    quote = (await db.execute(select(Quotation).where(Quotation.share_token == "quote-tok"))).scalars().first()
    assert quote.client_id == client_id
    assert not (await _client(db, client_id)).is_invited
