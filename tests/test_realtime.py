"""Live updates: change notices and who may hear them (app/realtime).

Unit tests run everywhere. The database test runs only when TEST_DATABASE_URL
points at a local throwaway database whose name contains "test".
"""
import asyncio
import json
import os

import pytest
from sqlalchemy import Column, Integer, String
from sqlalchemy.orm import declarative_base

from app.realtime import changes
from app.realtime.hub import Hub, Subscriber, listen_dsn
from app.realtime.router import client_filter, document_filter, partner_filter, staff_filter

Base = declarative_base()


class FakeBooking(Base):
    __tablename__ = "bookings"
    id = Column(Integer, primary_key=True)
    tenant_id = Column(Integer, nullable=False)
    client_id = Column(Integer)
    status = Column(String, default="pending")


class FakeSecret(Base):
    __tablename__ = "refresh_tokens"
    id = Column(Integer, primary_key=True)
    tenant_id = Column(Integer)


# ── notices ──────────────────────────────────────────────────────────────
def test_describe_reads_owner_ids_and_skips_untracked_tables():
    b = FakeBooking(id=5, tenant_id=2, client_id=9)
    notice = changes.describe(b)
    assert notice["k"] == "bookings" and notice["t"] == 2 and notice["c"] == 9
    assert changes.describe(FakeSecret(id=1, tenant_id=2)) is None


def test_payloads_stay_under_the_postgres_limit():
    rows = [{"k": "bookings", "id": i, "t": 1, "c": i} for i in range(1000)]
    out = changes.payloads(rows)
    assert len(out) > 1
    assert all(len(p) < 8000 for p in out)
    assert sum(len(json.loads(p)) for p in out) == 1000


# ── who hears what ───────────────────────────────────────────────────────
def test_staff_hear_only_their_agency_and_platform_admins_hear_all():
    mine = staff_filter(1, False)
    assert mine({"k": "bookings", "id": 1, "t": 1})
    assert not mine({"k": "bookings", "id": 1, "t": 2})
    assert not mine({"k": "tenants", "id": 3})
    assert staff_filter(None, True)({"k": "tenants", "id": 3, "t": 3})


def test_client_hears_own_rows_and_their_bookings_documents_only():
    wants = client_filter(1, 7, {40})
    assert wants({"k": "clients", "id": 7, "t": 1})
    assert not wants({"k": "clients", "id": 8, "t": 1})
    assert wants({"k": "drivers", "id": 3, "t": 1, "c": 7})
    assert wants({"k": "invoices", "id": 2, "t": 1, "b": 40})
    assert not wants({"k": "invoices", "id": 3, "t": 1, "b": 41})
    assert not wants({"k": "invoices", "id": 2, "t": 2, "b": 40})  # other agency, same ids
    assert not wants({"k": "vehicles", "id": 1, "t": 1})
    # a new booking of theirs: its documents follow
    assert wants({"k": "bookings", "id": 41, "t": 1, "c": 7})
    assert wants({"k": "contracts", "id": 9, "t": 1, "b": 41})


def test_partner_hears_only_rows_marked_with_their_id():
    wants = partner_filter(1, 4)
    assert wants({"k": "partner_trips", "id": 1, "t": 1, "p": 4})
    assert wants({"k": "vehicles", "id": 2, "t": 1, "p": 4})
    assert not wants({"k": "vehicles", "id": 3, "t": 1, "p": 5})
    assert not wants({"k": "bookings", "id": 3, "t": 1, "c": 9})
    assert wants({"k": "partners", "id": 4, "t": 1})
    assert not wants({"k": "partners", "id": 5, "t": 1})


def test_shared_link_hears_only_its_document_and_booking():
    wants = document_filter(1, "contracts", 10, 40)
    assert wants({"k": "contracts", "id": 10, "t": 1, "b": 40})
    assert wants({"k": "invoices", "id": 3, "t": 1, "b": 40})
    assert wants({"k": "bookings", "id": 40, "t": 1, "c": 7})
    assert not wants({"k": "contracts", "id": 11, "t": 1, "b": 41})
    assert not wants({"k": "clients", "id": 7, "t": 1})
    assert not wants({"k": "contracts", "id": 10, "t": 2, "b": 40})


def test_shared_link_hears_its_client_and_agency_details():
    wants = document_filter(1, "quotations", 5, 40, client_id=7)
    assert wants({"k": "clients", "id": 7, "t": 1})
    assert not wants({"k": "clients", "id": 8, "t": 1})
    assert wants({"k": "tenant", "id": 2, "t": 1})
    assert not wants({"k": "tenant", "id": 2, "t": 2})


def test_a_slow_stream_is_told_to_resync_instead_of_growing_forever():
    async def run():
        sub = Subscriber(wants=lambda n: True)
        sub.offer([{"k": "bookings", "id": i} for i in range(500)])
        assert sub.resync and sub.queue.qsize() == 1
        assert sub.queue.get_nowait() == {"k": "*"}
    asyncio.run(run())


def test_hub_routes_notices_to_the_right_streams():
    async def run():
        hub = Hub()
        a, b = Subscriber(wants=staff_filter(1, False)), Subscriber(wants=staff_filter(2, False))
        hub.add(a)
        hub.add(b)
        hub._on_notify(None, 0, changes.CHANNEL, json.dumps([{"k": "bookings", "id": 1, "t": 1}]))
        assert a.queue.qsize() == 1 and b.queue.qsize() == 0
        hub.remove(a)
        hub._on_notify(None, 0, changes.CHANNEL, "not json")
    asyncio.run(run())


def test_listen_dsn_drops_the_driver_name():
    assert listen_dsn("postgresql+asyncpg://u:p@h/db") == "postgresql://u:p@h/db"
    assert listen_dsn("postgres://u:p@h/db") == "postgresql://u:p@h/db"


# ── real database: committed saves are announced, rolled-back ones are not ──
TEST_DB = os.environ.get("TEST_DATABASE_URL", "")
_DB_NAME = TEST_DB.split("?", 1)[0].rsplit("/", 1)[-1]
needs_db = pytest.mark.skipif(
    "test" not in _DB_NAME or not ("localhost" in TEST_DB or "127.0.0.1" in TEST_DB or "host=/" in TEST_DB),
    reason="needs a local throwaway TEST_DATABASE_URL",
)


@needs_db
def test_commit_announces_and_rollback_does_not():
    import asyncpg
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    async def run():
        engine = create_async_engine(TEST_DB)
        async with engine.begin() as conn:
            await conn.run_sync(lambda c: Base.metadata.drop_all(c))
            await conn.run_sync(lambda c: Base.metadata.create_all(c))
        heard: list = []
        listener = await asyncpg.connect(listen_dsn(TEST_DB))
        await listener.add_listener(changes.CHANNEL, lambda *a: heard.append(json.loads(a[3])))
        make = async_sessionmaker(engine, expire_on_commit=False)

        async with make() as s:  # committed: announced once, after commit
            s.add(FakeBooking(id=1, tenant_id=3, client_id=8))
            await s.flush()
            await asyncio.sleep(0.2)
            assert heard == []  # nothing before commit
            await s.commit()
        await asyncio.sleep(0.3)
        assert heard == [[{"k": "bookings", "id": 1, "t": 3, "c": 8}]]

        heard.clear()
        async with make() as s:  # rolled back: never announced
            s.add(FakeBooking(id=2, tenant_id=3))
            await s.flush()
            await s.rollback()
        await asyncio.sleep(0.3)
        assert heard == []

        async with make() as s:  # untracked table: silent; unchanged load: silent
            s.add(FakeSecret(id=1, tenant_id=3))
            row = await s.get(FakeBooking, 1)
            row.status = row.status
            await s.commit()
        await asyncio.sleep(0.3)
        assert heard == []

        async with make() as s:  # update and delete both announced
            row = await s.get(FakeBooking, 1)
            row.status = "active"
            await s.commit()
            await s.delete(row)
            await s.commit()
        await asyncio.sleep(0.3)
        assert [n[0]["id"] for n in heard] == [1, 1]

        await listener.close()
        await engine.dispose()

    asyncio.run(run())


@needs_db
def test_hub_delivers_committed_changes_to_the_right_stream():
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    async def run():
        engine = create_async_engine(TEST_DB)
        async with engine.begin() as conn:
            await conn.run_sync(lambda c: Base.metadata.drop_all(c))
            await conn.run_sync(lambda c: Base.metadata.create_all(c))
        hub = Hub()
        agency3, agency4 = Subscriber(wants=staff_filter(3, False)), Subscriber(wants=staff_filter(4, False))
        hub.add(agency3)
        hub.add(agency4)
        hub.start(listen_dsn(TEST_DB))
        await asyncio.wait_for(agency3.queue.get(), 5)  # the resync sent once listening starts
        await agency4.queue.get()
        make = async_sessionmaker(engine)
        async with make() as s:
            s.add(FakeBooking(id=10, tenant_id=3))
            await s.commit()
        got = await asyncio.wait_for(agency3.queue.get(), 5)
        assert got["k"] == "bookings" and got["id"] == 10
        await asyncio.sleep(0.3)
        assert agency4.queue.empty()
        await hub.stop()
        await engine.dispose()

    asyncio.run(run())
