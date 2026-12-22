"""Client documents stay with the right person, end to end, on a real database.

Covers the invite flow (upload → submit / revoke), agency uploads and
re-uploads. Needs a THROWAWAY Postgres: the test creates and drops every table.

    TEST_DATABASE_URL=postgresql+asyncpg://user@/some_test_db?host=/path/to/socket&port=5432

Skipped unless TEST_DATABASE_URL is set, names a database containing "test",
and points at a local host or socket. Never point it at production.
"""
import io
import os
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from urllib.parse import urlparse, parse_qs

import pytest
import pytest_asyncio
from fastapi import Request, UploadFile
from PIL import Image
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

TEST_DB = os.environ.get("TEST_DATABASE_URL", "")


def _is_safe_local_test_db(url: str) -> bool:
    if not url:
        return False
    parsed = urlparse(url)
    host = parsed.hostname or parse_qs(parsed.query).get("host", [""])[0]
    local = host in ("localhost", "127.0.0.1", "::1") or host.startswith("/")
    return local and "test" in parsed.path.lstrip("/")


pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(
        not _is_safe_local_test_db(TEST_DB),
        reason="needs TEST_DATABASE_URL pointing at a local throwaway *test* database",
    ),
]


# ── Fixtures ────────────────────────────────────────────────────────────────

def _onboarding_tables(metadata):
    """The tables onboarding touches, plus every table they reference."""
    wanted = ["tenants", "users", "tenant_profiles", "clients", "client_invites",
              "document_registry", "quotations", "drivers"]
    seen, todo = set(), list(wanted)
    while todo:
        name = todo.pop()
        if name in seen:
            continue
        seen.add(name)
        todo.extend(fk.column.table.name for fk in metadata.tables[name].foreign_keys)
    return [metadata.tables[name] for name in seen]


@pytest_asyncio.fixture
async def db():
    from sqlalchemy import text

    import app.models  # noqa: F401  (register every table)
    import app.models.document_registry  # noqa: F401  (not exported by app.models)
    from app.db.database import Base, RlsAsyncSession

    async def reset_schema(conn):
        # Throwaway test database only (see the guard above).
        await conn.execute(text("DROP SCHEMA public CASCADE"))
        await conn.execute(text("CREATE SCHEMA public"))

    engine = create_async_engine(TEST_DB)
    async with engine.begin() as conn:
        await reset_schema(conn)
        await conn.run_sync(Base.metadata.create_all, tables=_onboarding_tables(Base.metadata))
    session = async_sessionmaker(engine, class_=RlsAsyncSession, expire_on_commit=False)()
    try:
        yield session
    finally:
        await session.close()
        async with engine.begin() as conn:
            await reset_schema(conn)
        await engine.dispose()


@pytest.fixture
def storage(monkeypatch):
    """Fake file storage: records stored and deleted URLs."""
    from app.routers import client_invites, client_vetting
    from app.routers.client import documents
    from app.services import storage as storage_service

    state = SimpleNamespace(stored=[], deleted=[])

    async def fake_upload(file, tenant_id, category="default"):
        url = f"https://files.test/tenant_{tenant_id}/{category}/{uuid.uuid4().hex}.png"
        state.stored.append(url)
        return url

    def fake_delete(url, tenant_id):
        state.deleted.append(url)

    async def no_cache(*_args, **_kwargs):
        return None

    def real_storage_reached():
        pytest.fail("a test reached real file storage")

    monkeypatch.setattr(storage_service, "upload_file", fake_upload)
    monkeypatch.setattr(storage_service, "_get_backend", real_storage_reached)
    for module in (client_invites, documents, client_vetting):
        monkeypatch.setattr(module, "upload_file", fake_upload, raising=False)
        monkeypatch.setattr(module, "delete_file", fake_delete)
        monkeypatch.setattr(module, "invalidate_client_cache", no_cache)
    return state


def _png(seed: int) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (32, 32), (seed % 256, (seed * 7) % 256, (seed * 13) % 256)).save(buffer, "PNG")
    return buffer.getvalue()


def _upload(seed: int) -> UploadFile:
    return UploadFile(
        filename=f"doc{seed}.png",
        file=io.BytesIO(_png(seed)),
        headers={"content-type": "image/png"},
    )


def _request(path: str = "/") -> Request:
    return Request({"type": "http", "method": "POST", "path": path, "headers": []})


async def _tenant(db, tenant_id: int):
    from app.models.tenants import Tenant

    db.add(Tenant(id=tenant_id, name=f"Agency {tenant_id}", email=f"agency{tenant_id}@example.test"))
    await db.commit()


async def _client(db, *, client_id: int, tenant_id: int, phone: str, id_number: str):
    from app.models.clients import Client, ClientStatus

    client = Client(
        id=client_id, tenant_id=tenant_id, status=ClientStatus.pending,
        first_name="Existing", last_name=f"Client{client_id}", full_name=f"Existing Client{client_id}",
        phone=phone, id_type="national_id", id_number=id_number,
    )
    db.add(client)
    await db.commit()
    return client


async def _invite(db, *, invite_id: int, tenant_id: int, token: str):
    from app.models.client_invite import ClientInvite, ClientInviteStatus

    invite = ClientInvite(
        id=invite_id, tenant_id=tenant_id, token=token, status=ClientInviteStatus.pending,
        expires_at=datetime.now(timezone.utc) + timedelta(days=3),
    )
    db.add(invite)
    await db.commit()
    return invite


async def _registry(db, **filters):
    from app.models.document_registry import DocumentRegistry

    stmt = select(DocumentRegistry)
    for key, value in filters.items():
        stmt = stmt.where(getattr(DocumentRegistry, key) == value)
    return (await db.execute(stmt.order_by(DocumentRegistry.id))).scalars().all()


async def _invite_upload(db, token: str, field: str, seed: int):
    from app.routers import client_invites

    return await client_invites.upload_invite_document.__wrapped__(
        request=_request(), token=token, file=_upload(seed), field=field, db=db,
    )


async def _invite_submit(db, token: str, *, phone: str, id_number: str):
    from app.routers import client_invites
    from app.schemas.client_invite import ClientIntakeCreate

    return await client_invites.submit_invite.__wrapped__(
        request=_request(), token=token, db=db,
        payload=ClientIntakeCreate(
            first_name="New", last_name="Person", phone=phone,
            id_type="national_id", id_number=id_number,
        ),
    )


async def _registry_row(db, tenant_id, owner_type, owner_id, slot, seed):
    from app.models.document_registry import DocumentRegistry
    from app.services.document_security import hash_bytes

    db.add(DocumentRegistry(
        tenant_id=tenant_id, owner_type=owner_type, owner_id=owner_id, slot=slot,
        file_hash=hash_bytes(_png(seed)), file_ref=f"https://files.test/tenant_{tenant_id}/existing-{seed}.png",
    ))
    await db.commit()


# ── Invite flow ─────────────────────────────────────────────────────────────

async def test_invite_documents_never_touch_a_client_with_the_same_number(db, storage):
    """Invite #5 at agency 1; client #5 belongs to agency 2."""
    await _tenant(db, 1)
    await _tenant(db, 2)
    await _client(db, client_id=5, tenant_id=2, phone="+254700000005", id_number="5555555")
    await _registry_row(db, 2, "client", 5, "id_front", seed=500)
    await _invite(db, invite_id=5, tenant_id=1, token="tok-five")

    await _invite_upload(db, "tok-five", "id_front", seed=1)
    new_client = await _invite_submit(db, "tok-five", phone="+254711111111", id_number="1111111")

    other_agency_rows = await _registry(db, tenant_id=2)
    assert [(r.owner_type, r.owner_id, r.is_active) for r in other_agency_rows] == [("client", 5, True)]

    mine = await _registry(db, tenant_id=1)
    assert [(r.owner_type, r.owner_id, r.slot, r.is_active) for r in mine] == [
        ("client", new_client.id, "id_front", True)
    ]
    assert new_client.id_image_front == mine[0].file_ref


async def test_invite_reupload_replaces_the_earlier_document(db, storage):
    await _tenant(db, 1)
    await _invite(db, invite_id=7, tenant_id=1, token="tok-seven")

    await _invite_upload(db, "tok-seven", "id_front", seed=1)
    first_url = storage.stored[-1]
    await _invite_upload(db, "tok-seven", "id_front", seed=2)
    second_url = storage.stored[-1]
    client = await _invite_submit(db, "tok-seven", phone="+254722222222", id_number="2222222")

    rows = await _registry(db, tenant_id=1, slot="id_front")
    assert [(r.file_ref, r.is_active) for r in rows] == [(first_url, False), (second_url, True)]
    assert all(r.owner_type == "client" and r.owner_id == client.id for r in rows)
    assert client.id_image_front == second_url
    assert first_url in storage.deleted


async def test_same_document_again_on_the_same_invite_is_allowed(db, storage):
    await _tenant(db, 1)
    await _invite(db, invite_id=8, tenant_id=1, token="tok-eight")

    await _invite_upload(db, "tok-eight", "id_front", seed=3)
    await _invite_upload(db, "tok-eight", "id_front", seed=3)

    active = [r for r in await _registry(db, tenant_id=1) if r.is_active]
    assert len(active) == 1


async def test_revoked_invite_releases_documents_for_a_new_link(db, storage):
    from app.routers import client_invites

    await _tenant(db, 1)
    old = await _invite(db, invite_id=9, tenant_id=1, token="tok-old")
    await _invite_upload(db, "tok-old", "id_front", seed=4)
    await client_invites.revoke_invite.__wrapped__(
        request=_request(), invite_id=old.id, db=db,
        current_user=SimpleNamespace(tenant_id=1),
    )

    await _invite(db, invite_id=10, tenant_id=1, token="tok-new")
    await _invite_upload(db, "tok-new", "id_front", seed=4)
    client = await _invite_submit(db, "tok-new", phone="+254733333333", id_number="3333333")

    active = [r for r in await _registry(db, tenant_id=1) if r.is_active]
    assert [(r.owner_type, r.owner_id) for r in active] == [("client", client.id)]


async def test_two_pending_invites_with_one_document_only_one_becomes_a_client(db, storage):
    from app.core.errors import ConflictError

    await _tenant(db, 1)
    await _invite(db, invite_id=11, tenant_id=1, token="tok-a")
    await _invite(db, invite_id=12, tenant_id=1, token="tok-b")
    await _invite_upload(db, "tok-a", "id_front", seed=5)
    await _invite_upload(db, "tok-b", "id_front", seed=5)  # not a person yet: allowed

    await _invite_submit(db, "tok-a", phone="+254744444444", id_number="4444444")
    with pytest.raises(ConflictError):
        await _invite_submit(db, "tok-b", phone="+254755555555", id_number="5555556")


async def test_document_of_an_existing_client_is_refused_on_an_invite(db, storage):
    from app.core.errors import ConflictError

    await _tenant(db, 1)
    await _client(db, client_id=40, tenant_id=1, phone="+254766666666", id_number="6666666")
    await _registry_row(db, 1, "client", 40, "id_front", seed=6)
    await _invite(db, invite_id=13, tenant_id=1, token="tok-c")

    with pytest.raises(ConflictError):
        await _invite_upload(db, "tok-c", "id_front", seed=6)


async def test_unused_driver_documents_are_released_on_submit(db, storage):
    await _tenant(db, 1)
    await _invite(db, invite_id=14, tenant_id=1, token="tok-d")
    await _invite_upload(db, "tok-d", "driver_id_front", seed=7)
    driver_url = storage.stored[-1]

    client = await _invite_submit(db, "tok-d", phone="+254777777777", id_number="7777777")

    rows = await _registry(db, tenant_id=1)
    assert [(r.owner_id, r.is_active) for r in rows] == [(client.id, False)]
    assert client.driver_id_image_front is None
    assert driver_url in storage.deleted


async def test_upload_made_before_the_fix_is_adopted_not_given_to_the_real_client(db, storage):
    """Old-style row ('client', invite.id) while client #15 really exists."""
    from app.models.document_registry import DocumentRegistry
    from app.services.document_security import hash_bytes

    await _tenant(db, 1)
    await _client(db, client_id=15, tenant_id=1, phone="+254788888888", id_number="8888888")
    await _registry_row(db, 1, "client", 15, "id_front", seed=800)  # the real client's own ID
    invite = await _invite(db, invite_id=15, tenant_id=1, token="tok-legacy")
    legacy_url = "https://files.test/tenant_1/compliance/legacy.png"
    db.add(DocumentRegistry(
        tenant_id=1, owner_type="client", owner_id=15, slot="dl_front",
        file_hash=hash_bytes(_png(9)), file_ref=legacy_url,
    ))
    invite.uploaded_files = {"dl_front": legacy_url}
    await db.commit()

    new_client = await _invite_submit(db, "tok-legacy", phone="+254799999999", id_number="9999999")

    real_client_rows = await _registry(db, tenant_id=1, owner_id=15)
    assert [(r.slot, r.is_active) for r in real_client_rows] == [("id_front", True)]
    new_rows = await _registry(db, tenant_id=1, owner_id=new_client.id)
    assert [(r.slot, r.file_ref, r.is_active) for r in new_rows] == [("dl_front", legacy_url, True)]


# ── Agency uploads ──────────────────────────────────────────────────────────

async def test_agency_reupload_replaces_and_keeps_registry_in_step(db, storage):
    from app.routers.client import documents

    await _tenant(db, 1)
    await _client(db, client_id=20, tenant_id=1, phone="+254700000020", id_number="2020202")
    user = SimpleNamespace(role=None, tenant_id=1)

    await documents.upload_id_front.__wrapped__(request=_request(), client_id=20, file=_upload(21), db=db, current_user=user)
    first_url = storage.stored[-1]
    client = await documents.upload_id_front.__wrapped__(request=_request(), client_id=20, file=_upload(22), db=db, current_user=user)
    second_url = storage.stored[-1]

    rows = await _registry(db, tenant_id=1, owner_id=20, slot="id_front")
    assert [(r.file_ref, r.is_active) for r in rows] == [(first_url, False), (second_url, True)]
    assert client.id_image_front == second_url
    assert first_url in storage.deleted


async def test_agency_cannot_attach_another_clients_document(db, storage):
    from app.core.errors import ConflictError
    from app.routers.client import documents

    await _tenant(db, 1)
    await _client(db, client_id=30, tenant_id=1, phone="+254700000030", id_number="3030303")
    await _client(db, client_id=31, tenant_id=1, phone="+254700000031", id_number="3131313")
    user = SimpleNamespace(role=None, tenant_id=1)

    await documents.upload_id_front.__wrapped__(request=_request(), client_id=30, file=_upload(30), db=db, current_user=user)
    with pytest.raises(ConflictError):
        await documents.upload_id_front.__wrapped__(request=_request(), client_id=31, file=_upload(30), db=db, current_user=user)
