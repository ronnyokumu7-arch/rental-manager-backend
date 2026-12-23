"""Shared setup for tests that need a REAL, THROWAWAY Postgres database.

    TEST_DATABASE_URL=postgresql+asyncpg://user@/some_test_db?host=/path/to/socket&port=5432

Tests using this are skipped unless TEST_DATABASE_URL is set, names a database
containing "test", and points at a local host or socket. Each test drops and
recreates the public schema, so never point it at a real database.
"""
import os
from contextlib import asynccontextmanager
from urllib.parse import parse_qs, urlparse

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

TEST_DB = os.environ.get("TEST_DATABASE_URL", "")


def is_safe_local_test_db(url: str) -> bool:
    if not url:
        return False
    parsed = urlparse(url)
    host = parsed.hostname or parse_qs(parsed.query).get("host", [""])[0]
    local = host in ("localhost", "127.0.0.1", "::1") or host.startswith("/")
    return local and "test" in parsed.path.lstrip("/")


requires_test_db = pytest.mark.skipif(
    not is_safe_local_test_db(TEST_DB),
    reason="needs TEST_DATABASE_URL pointing at a local throwaway *test* database",
)


def tables_with_references(metadata, wanted):
    """The named tables plus every table they reference by foreign key.

    (A full create_all fails on a duplicate index name in the models, and the
    migrations can't build a database from scratch, so tests build only what
    they use.)
    """
    seen, todo = set(), list(wanted)
    while todo:
        name = todo.pop()
        if name in seen:
            continue
        seen.add(name)
        todo.extend(fk.column.table.name for fk in metadata.tables[name].foreign_keys)
    return [metadata.tables[name] for name in seen]


async def _reset_schema(conn):
    await conn.execute(text("DROP SCHEMA public CASCADE"))
    await conn.execute(text("CREATE SCHEMA public"))


@asynccontextmanager
async def fresh_database(wanted_tables, *, autoflush=True):
    """Yield (session, engine) on a freshly built schema; wipe it afterwards.

    autoflush=False matches the app's real sessions (app/db/database.py): code
    must flush itself before reading back what it just changed."""
    assert is_safe_local_test_db(TEST_DB), "refusing to touch a non-test database"

    import app.models  # noqa: F401  (register every table)
    import app.models.document_registry  # noqa: F401  (not exported by app.models)
    from app.db.database import Base, RlsAsyncSession

    engine = create_async_engine(TEST_DB)
    async with engine.begin() as conn:
        await _reset_schema(conn)
        await conn.run_sync(
            Base.metadata.create_all, tables=tables_with_references(Base.metadata, wanted_tables)
        )
    session = async_sessionmaker(
        engine, class_=RlsAsyncSession, expire_on_commit=False, autoflush=autoflush
    )()
    try:
        yield session, engine
    finally:
        await session.close()
        async with engine.begin() as conn:
            await _reset_schema(conn)
        await engine.dispose()
