"""Corporate clients, step 1 (user decisions 2027-01-02): a company, its documents, contacts
and staff drivers. Needs a THROWAWAY Postgres: see tests/_realdb.py.
"""
from types import SimpleNamespace

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI
from sqlalchemy import select

from _realdb import fresh_database, requires_test_db

pytestmark = [pytest.mark.asyncio, requires_test_db]

PIN = "P051234567X"
ADMIN_CONTACT = {"full_name": "grace njeri", "phone": "0712 345 678", "email": "grace@acme.co.ke"}
FULL = {
    "name": "Acme  Logistics Ltd", "company_type": "limited", "registration_number": "PVT-abc 123", "tax_id": "p051234567x",
    "address": "Moi Avenue, Nairobi", "phone": "0722000111", "email": "Info@Acme.co.ke", "admin": ADMIN_CONTACT,
}
LIMITED_DOCS = ("incorporation_certificate", "cr12", "tax_certificate")


@pytest_asyncio.fixture
async def api(monkeypatch):
    import app.models.airport_transfer  # noqa: F401
    from app.companies import router as module
    from app.db.database import get_db
    from app.dependencies.auth import get_current_user
    from app.dependencies.subscription import require_active_subscription

    tables = ["tenants", "users", "clients", "client_invites", "drivers", "document_registry", "quotations",
              "tenant_profiles", "vehicles", "activity_logs", "companies", "company_contacts", "company_documents",
              "company_members", "company_terms"]
    async with fresh_database(tables, autoflush=False) as (db, _engine):
        from app.models.clients import Client, ClientStatus
        from app.models.tenants import Tenant
        from app.models.users import User, UserRole

        for i in (1, 2):
            db.add(Tenant(id=i, name=f"Agency {i}", email=f"agency{i}@example.test"))
        await db.commit()
        people = {}
        for uid, tenant, role in ((100, 1, UserRole.tenant_admin), (101, 1, UserRole.tenant_staff), (200, 2, UserRole.tenant_admin)):
            # Plain copies: a refused request rolls back, which would empty the database objects.
            people[uid] = SimpleNamespace(id=uid, tenant_id=tenant, role=role)
            db.add(User(id=uid, tenant_id=tenant, full_name=f"User {uid}", email=f"u{uid}@example.test",
                        password_hash="x", role=role))
        for cid, tenant in ((1, 1), (2, 1), (3, 2)):
            db.add(Client(id=cid, tenant_id=tenant, status=ClientStatus.active, first_name="Jane", last_name=f"W{cid}",
                          full_name=f"Jane W{cid}", phone=f"+25470000000{cid}", id_type="national_id", id_number=f"ID{cid}"))
        await db.commit()
        from sqlalchemy import text
        await db.execute(text("select setval('clients_id_seq', 1000)"))
        await db.commit()

        stored, deleted = [], []

        async def store(file, tenant_id, category):
            stored.append(f"http://files.test/{tenant_id}/{category}/{len(stored)}")
            return stored[-1]

        monkeypatch.setattr(module, "upload_file", store)
        monkeypatch.setattr(module, "delete_file", lambda url, tenant_id: deleted.append(url))

        who = {"id": 100}

        async def user():
            return people[who["id"]]

        async def session():
            try:
                yield db
            except Exception:
                await db.rollback()
                raise

        app = FastAPI()
        app.include_router(module.router)
        app.dependency_overrides = {get_current_user: user, require_active_subscription: user, get_db: session}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
            async def call(method, path, as_user=100, **kw):
                who["id"] = as_user
                r = await client.request(method, f"/companies{path}", **kw)
                return SimpleNamespace(code=r.status_code, body=r.json() if r.content else None)

            call.db, call.stored, call.deleted = db, stored, deleted
            yield call


async def _make(api, **changes):
    r = await api("POST", "/", json={**FULL, **changes})
    assert r.code == 201, r.body
    return r.body


async def _upload(api, cid, kind, as_user=101):
    return await api("POST", f"/{cid}/documents/{kind}", as_user=as_user,
                     files={"file": (f"{kind}.pdf", b"%PDF-1", "application/pdf")})


async def _approved(api, **changes):
    c = await _make(api, **changes)
    for kind in LIMITED_DOCS:
        assert (await _upload(api, c["id"], kind)).code == 200
    r = await api("POST", f"/{c['id']}/approve")
    assert r.code == 200, r.body
    return r.body


def _keys(body):
    return {m["key"] for m in body["missing"]}


async def test_a_company_can_be_saved_unfinished_and_says_what_is_missing(api):
    r = await api("POST", "/", as_user=101, json={"name": "Acme Ltd"})
    assert r.code == 201 and r.body["status"] == "pending"
    assert {"company_type", "registration_number", "tax_id", "address", "phone", "email", "admin"} == _keys(r.body)
    r = await api("PATCH", f"/{r.body['id']}", as_user=101, json=FULL)
    assert _keys(r.body) == set(LIMITED_DOCS)
    assert r.body["tax_id"] == PIN and r.body["registration_number"] == "PVT-ABC123"
    assert r.body["name"] == "Acme Logistics Ltd" and r.body["email"] == "info@acme.co.ke"
    assert r.body["admin"]["full_name"] == "Grace Njeri" and r.body["admin"]["phone"] == "+254712345678"
    assert (await api("POST", f"/{r.body['id']}/approve")).code == 400


@pytest.mark.parametrize("kind,docs", [
    ("limited", set(LIMITED_DOCS)), ("sole_proprietor", {"business_registration", "tax_certificate"}),
    ("partnership", {"business_registration", "tax_certificate"}), ("ngo", {"ngo_registration", "tax_certificate"}),
    ("government", {"official_letter", "tax_certificate"}),
])
async def test_each_type_needs_its_own_documents(api, kind, docs):
    c = await _make(api, company_type=kind, registration_number=None)
    assert _keys(c) - {"registration_number"} == docs
    assert ("registration_number" in _keys(c)) == (kind != "government")


async def test_only_an_admin_decides(api):
    c = await _make(api)
    for path in ("approve", "reject", "suspend", "reactivate", "allow-free-email", "archive", "restore"):
        r = await api("POST", f"/{c['id']}/{path}", as_user=101, json={"reason": "because"})
        assert r.code == 403, path


async def test_approval_lapses_when_what_was_checked_changes(api):
    c = await _approved(api)
    cid = c["id"]
    assert (await api("PATCH", f"/{cid}", json={"notes": "VIP", "address": "Kimathi St"})).body["status"] == "approved"
    r = await api("PATCH", f"/{cid}", as_user=101, json={"tax_id": "P059999999Z"})
    assert r.body["status"] == "pending" and "Check the company again" in r.body["status_reason"]
    assert (await api("POST", f"/{cid}/approve")).body["status"] == "approved"
    r = await _upload(api, cid, "cr12")
    assert r.body["status"] == "pending" and api.deleted == [api.stored[1]]
    await api("POST", f"/{cid}/approve")
    assert (await api("PATCH", f"/{cid}", json={"admin": None})).body["status"] == "pending"


async def test_reject_fix_and_suspend(api):
    c = await _make(api)
    cid = c["id"]
    assert (await api("POST", f"/{cid}/reject", json={"reason": " "})).code == 422
    r = await api("POST", f"/{cid}/reject", json={"reason": "CR12 is too old"})
    assert r.body["status"] == "rejected"
    assert (await api("POST", f"/{cid}/members", json={"client_id": 1})).code == 400
    r = await _upload(api, cid, "cr12")
    assert r.body["status"] == "pending" and r.body["status_reason"] == "CR12 is too old"
    for kind in LIMITED_DOCS:
        await _upload(api, cid, kind)
    await api("POST", f"/{cid}/approve")
    await api("POST", f"/{cid}/suspend", json={"reason": "Unpaid damage"})
    assert (await api("POST", f"/{cid}/approve")).code == 400
    assert (await api("POST", f"/{cid}/reactivate")).body["status"] == "approved"
    # Changed while suspended: reactivating doesn't bring the old approval back.
    await api("POST", f"/{cid}/suspend", json={"reason": "Again"})
    await api("PATCH", f"/{cid}", json={"name": "Other Ltd"})
    assert (await api("POST", f"/{cid}/reactivate")).body["status"] == "pending"


async def test_free_email_blocks_approval_until_an_admin_allows_it(api):
    c = await _make(api, email="acme@gmail.com")
    cid = c["id"]
    assert "free_email" in _keys(c) and c["free_emails"] == ["acme@gmail.com"]
    assert (await api("POST", f"/{cid}/allow-free-email", json={"reason": "Small firm"})).code == 400  # no documents yet
    for kind in LIMITED_DOCS:
        await _upload(api, cid, kind)
    assert (await api("POST", f"/{cid}/approve")).code == 400
    r = await api("POST", f"/{cid}/allow-free-email", json={"reason": "Small firm, documents fine"})
    assert r.body["free_email_allowed"] and not r.body["missing"]
    assert (await api("POST", f"/{cid}/approve")).body["status"] == "approved"
    # A different free address wasn't the one allowed.
    r = await api("PATCH", f"/{cid}", json={"email": "other@yahoo.com"})
    assert r.body["status"] == "pending" and not r.body["free_email_allowed"]


async def test_free_email_list():
    from app.companies.free_email import is_free_email

    for e in ("a@gmail.com", "a@yahoo.co.uk", "a@YAHOO.com", "a@outlook.com", "a@icloud.com", "a@proton.me", "a@live.co.uk"):
        assert is_free_email(e), e
    for e in ("a@acme.co.ke", "a@royride.com", "a@live.nation.com", "a@gmail.acme.com", None, ""):
        assert not is_free_email(e), e


async def test_the_same_pin_or_registration_number_once_per_agency(api):
    c = await _make(api)
    r = await api("POST", "/", json={"name": "Copy", "tax_id": "P051234567X"})
    assert r.code == 409 and "Acme Logistics Ltd" in r.body["detail"]["message"]
    assert (await api("POST", "/", json={"name": "Copy", "registration_number": "pvt-ABC123"})).code == 409
    await api("POST", f"/{c['id']}/archive")
    r = await api("POST", "/", json={"name": "Copy", "tax_id": PIN})
    assert r.code == 409 and "archived" in r.body["detail"]["message"]
    assert (await api("POST", "/", as_user=200, json=FULL)).code == 201  # another agency may have it too
    # Companies without numbers yet don't clash with each other.
    assert (await api("POST", "/", json={"name": "A"})).code == 201 and (await api("POST", "/", json={"name": "B"})).code == 201


async def test_bad_input_is_explained(api):
    for bad in ({"tax_id": "12345"}, {"email": "nope"}, {"phone": "12"}, {"company_type": "circus"}):
        assert (await api("POST", "/", json={"name": "X", **bad})).code == 422, bad
    c = await _make(api)
    assert (await api("PATCH", f"/{c['id']}", json={"name": "  "})).code == 422
    assert (await api("POST", f"/{c['id']}/documents/passport",
                      files={"file": ("a.pdf", b"x", "application/pdf")})).code == 400
    assert (await api("POST", f"/{c['id']}/documents/cr12",
                      files={"file": ("a.exe", b"x", "application/octet-stream")})).code == 422


async def test_staff_drivers_link_leave_and_come_back(api):
    a, b = await _make(api), await _make(api, name="Beta Ltd", tax_id="P051111111B", registration_number="B1")
    r = await api("POST", f"/{a['id']}/members", as_user=101, json={"client_id": 1, "work_email": "jane@acme.co.ke"})
    assert r.code == 201 and r.body[0]["work_email"] == "jane@acme.co.ke"
    r = await api("POST", f"/{b['id']}/members", json={"client_id": 1})
    assert r.code == 409 and "Acme Logistics Ltd" in r.body["detail"]["message"]
    assert (await api("GET", "/by-client/1")).body["name"] == "Acme Logistics Ltd"
    assert (await api("GET", "/")).body[0]["staff_count"] == 1
    member = (await api("GET", f"/{a['id']}/members")).body[0]["id"]
    assert (await api("PATCH", f"/{a['id']}/members/{member}", json={"work_email": "j@gmail.com"})).code == 422
    r = await api("DELETE", f"/{a['id']}/members/{member}", as_user=101)
    assert r.body[0]["left_at"] and (await api("GET", "/by-client/1")).body is None
    assert (await api("DELETE", f"/{a['id']}/members/{member}")).code == 404
    assert (await api("POST", f"/{b['id']}/members", json={"client_id": 1})).code == 201
    from app.models.clients import Client
    assert (await api.db.get(Client, 1)).email is None  # their own email is untouched


async def test_invite_makes_a_linked_person_and_deleting_them_cleans_up(api):
    from app.companies.models import CompanyMember
    from app.models.clients import Client
    from app.services.invited_clients import delete_invited_client

    c = await _make(api)
    person = {"first_name": "Peter", "last_name": "Otieno", "phone": "0733 111 222", "work_email": "peter@acme.co.ke"}
    r = await api("POST", f"/{c['id']}/members/invite", as_user=101, json=person)
    assert r.code == 201 and r.body["token"]
    m = (await api("GET", f"/{c['id']}/members")).body[0]
    assert m["is_invited"] and m["full_name"] == "Peter Otieno" and m["work_email"] == "peter@acme.co.ke"
    assert (await api("POST", f"/{c['id']}/members/invite", json=person)).code == 409
    assert (await api("POST", f"/{c['id']}/members/invite", json={**person, "phone": "0733111333", "work_email": "p@gmail.com"})).code == 422
    await delete_invited_client(api.db, await api.db.get(Client, m["client_id"]))
    await api.db.commit()
    assert (await api.db.execute(select(CompanyMember.id))).scalars().all() == []


async def test_the_invite_link_keeps_the_company(api, monkeypatch):
    """Filling in the link turns the same row into a normal client, still linked."""
    from fastapi import Request

    from app.routers import client_invites
    from app.schemas.client_invite import ClientIntakeCreate

    c = await _make(api)
    r = await api("POST", f"/{c['id']}/members/invite",
                  json={"first_name": "Peter", "last_name": "Otieno", "phone": "0733 111 222"})
    request = Request({"type": "http", "method": "POST", "path": "/", "headers": [], "client": ("127.0.0.1", 1)})
    await client_invites.submit_invite.__wrapped__(
        request=request, token=r.body["token"], db=api.db, payload=ClientIntakeCreate(
            first_name="Peter", last_name="Otieno", phone="0733111222", email="peter@gmail.com",
            id_type="national_id", id_number="12345678"))
    m = (await api("GET", f"/{c['id']}/members")).body[0]
    assert not m["is_invited"] and m["left_at"] is None and m["client_status"] == "pending"


async def test_another_agency_sees_nothing(api):
    c = await _make(api)
    await api("POST", f"/{c['id']}/members", json={"client_id": 1})
    for method, path in (("GET", ""), ("GET", "/members"), ("PATCH", ""), ("POST", "/approve"), ("DELETE", "/documents/cr12")):
        r = await api(method, f"/{c['id']}{path}", as_user=200, **({"json": {}} if method == "PATCH" else {}))
        assert r.code == 404, (method, path)
    assert (await api("GET", "/", as_user=200)).body == []
    assert (await api("GET", "/by-client/1", as_user=200)).body is None
    mine = (await api("POST", "/", as_user=200, json={"name": "Mine"})).body
    assert (await api("POST", f"/{mine['id']}/members", as_user=200, json={"client_id": 1})).code == 404


async def test_archive_and_restore(api):
    c = await _approved(api)
    await api("POST", f"/{c['id']}/archive")
    assert (await api("GET", "/")).body == [] and len((await api("GET", "/?archived=true")).body) == 1
    assert (await api("PATCH", f"/{c['id']}", json={"notes": "x"})).code == 400
    assert (await api("POST", f"/{c['id']}/members", json={"client_id": 1})).code == 400
    assert (await api("POST", f"/{c['id']}/restore")).body["status"] == "approved"
