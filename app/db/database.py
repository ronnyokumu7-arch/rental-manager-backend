# app/db/database.py
import logging
from urllib.parse import urlparse, urlunparse

from sqlalchemy import Column, DateTime, Integer, ForeignKey, text
from sqlalchemy.sql import func
from sqlalchemy.ext.asyncio import create_async_engine, AsyncSession, async_sessionmaker
from sqlalchemy.orm import declarative_base

from app.core.config import get_settings

logger = logging.getLogger(__name__)
settings = get_settings()

# ─────────────────────────────────────────────────────────────────────────────
# 1. Smart URL formatting: Ensure we use the asyncpg driver
#    (Redundant safety — config.py already converts, but belt-and-braces)
# ─────────────────────────────────────────────────────────────────────────────
db_url = settings.database_url
if db_url.startswith("postgresql://"):
    db_url = db_url.replace("postgresql://", "postgresql+asyncpg://", 1)
elif db_url.startswith("postgres://"):
    db_url = db_url.replace("postgres://", "postgresql+asyncpg://", 1)

# ─────────────────────────────────────────────────────────────────────────────
# 2. Sanitized URL for logging (redact password, keep host for diagnostics)
# ─────────────────────────────────────────────────────────────────────────────
def _sanitize_url(url: str) -> str:
    """Return URL with password redacted, for safe logging."""
    try:
        parsed = urlparse(url)
        if parsed.password:
            netloc = parsed.netloc.replace(f":{parsed.password}@", ":***@")
            return urlunparse(parsed._replace(netloc=netloc))
        return url
    except Exception:
        return "<unparseable-url>"

# ─────────────────────────────────────────────────────────────────────────────
# 3. ✅ CONSERVATIVE POOL — sized for the $7 Render tier (512 MB / 0.5 CPU).
#    Previous values (pool_size=20, max_overflow=30) exhausted connections
#    under burst and risked OOM. Recycle at 270s matches Render's Postgres
#    ~5-min idle timeout (1 hour = stale pool = 500s on first use).
# ─────────────────────────────────────────────────────────────────────────────
engine = create_async_engine(
    db_url,
    echo=False,
    pool_size=5,               # ✅ Render-tuned (was 20)
    max_overflow=10,           # ✅ Render-tuned (was 30)
    pool_pre_ping=True,        # ✅ Verify connection is alive before using it
    pool_recycle=270,          # ✅ Match Render's ~5-min idle timeout
    pool_timeout=30,
)

async def set_rls_context(
    session: AsyncSession,
    *,
    user_id: int | None = None,
    tenant_id: int | None = None,
    is_super_admin: bool = False,
    is_investor: bool = False,
    is_system: bool = False,
    public_token: str | None = None,
    public_token_hash: str | None = None,
    public_user_id: int | None = None,
    public_email: str | None = None,
    partner_id: int | None = None,
    partner_tenant_id: int | None = None,
) -> None:
    """Set transaction-local identity values consumed by PostgreSQL RLS.

    A partner session carries ONLY ``partner_id`` and ``partner_tenant_id``.
    It must never carry ``tenant_id``: every core table's policy matches on
    ``app.tenant_id``, so a partner session with one would see the agency's
    bookings and clients. That combination is refused here.
    """
    if partner_id is not None or partner_tenant_id is not None:
        if partner_id is None or partner_tenant_id is None:
            raise ValueError("A partner session needs both partner_id and partner_tenant_id.")
        other_identity = (
            user_id, tenant_id, public_token, public_token_hash, public_user_id, public_email,
        )
        if any(value is not None for value in other_identity) or is_super_admin or is_investor or is_system:
            raise ValueError("A partner session cannot carry any staff, tenant, system or public identity.")

    values = {
        "app.user_id": "" if user_id is None else str(user_id),
        "app.tenant_id": "" if tenant_id is None else str(tenant_id),
        "app.is_super_admin": "true" if is_super_admin else "false",
        "app.is_investor": "true" if is_investor else "false",
        "app.is_system": "true" if is_system else "false",
        "app.public_token": "" if public_token is None else public_token,
        "app.public_token_hash": "" if public_token_hash is None else public_token_hash,
        "app.public_user_id": "" if public_user_id is None else str(public_user_id),
        "app.public_email": "" if public_email is None else public_email,
        "app.partner_id": "" if partner_id is None else str(partner_id),
        "app.partner_tenant_id": "" if partner_tenant_id is None else str(partner_tenant_id),
    }
    session.info["rls_context"] = values
    for setting, value in values.items():
        await session.execute(
            text("SELECT set_config(:setting, :value, true)"),
            {"setting": setting, "value": value},
        )


async def set_system_rls_context(session: AsyncSession) -> None:
    await set_rls_context(session, is_system=True)


async def set_public_rls_context(session: AsyncSession, token: str) -> None:
    await set_rls_context(session, public_token=token)


class RlsAsyncSession(AsyncSession):
    """Async session that preserves transaction-local RLS context."""

    async def _restore_rls_context(self) -> None:
        values = self.info.get("rls_context")
        if not values:
            return
        for setting, value in values.items():
            await self.execute(
                text("SELECT set_config(:setting, :value, true)"),
                {"setting": setting, "value": value},
            )

    async def commit(self) -> None:
        await super().commit()
        await self._restore_rls_context()

    async def rollback(self) -> None:
        await super().rollback()
        await self._restore_rls_context()


# ─────────────────────────────────────────────────────────────────────────────
# 4. Async Session Factory
# ─────────────────────────────────────────────────────────────────────────────
AsyncSessionLocal = async_sessionmaker(
    bind=engine,
    class_=RlsAsyncSession,
    expire_on_commit=False,      # ⚠️ CRUCIAL: Prevents "Object is no longer bound to session" errors in async
    autocommit=False,
    autoflush=False,
)

# ─────────────────────────────────────────────────────────────────────────────
# 5. Base class for declarative models
# ─────────────────────────────────────────────────────────────────────────────
Base = declarative_base()

# ─────────────────────────────────────────────────────────────────────────────
# 6. ✅ PRODUCTION-READY AUDIT MIXIN
# ─────────────────────────────────────────────────────────────────────────────
class AuditMixin:
    """
    Mixin to add standard audit fields to any SQLAlchemy model.
    Inherit from this alongside Base (e.g., class User(Base, AuditMixin):)
    """
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)

    created_by = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True)


# ─────────────────────────────────────────────────────────────────────────────
# 7. ✅ STARTUP CONNECTIVITY TEST
#    Uses print() — logger.info() is filtered out by Render's default logging
#    level and would make the test silently invisible.
# ─────────────────────────────────────────────────────────────────────────────
async def test_db_connection() -> bool:
    """
    Test database connectivity at startup.
    Returns True if connected, False otherwise.
    """
    sanitized = _sanitize_url(db_url)
    print(f"🔗 Testing database connection: {sanitized}")

    try:
        async with engine.begin() as conn:
            result = await conn.execute(text("SELECT 1"))
            result.scalar()
        print("✅ Database connection verified successfully")
        return True
    except Exception as e:
        print(f"❌ Database connection failed: {type(e).__name__}: {e}")
        print(f"   URL: {sanitized}")
        print("   Action: Check that DATABASE_URL host is resolvable from this service")
        print("   Render: Verify the Postgres instance is in the same region as this web service")
        return False


# ─────────────────────────────────────────────────────────────────────────────
# 8. FastAPI Dependency for getting async DB sessions
#    Auto-commits on success as a safety net for endpoints that forget to commit.
#    Endpoints that explicitly commit are unaffected (second commit is a no-op).
# ─────────────────────────────────────────────────────────────────────────────
async def get_db() -> AsyncSession:
    """
    Dependency to get an async database session.
    Ensures the session is properly committed/rolled back and closed after the request.
    """
    async with AsyncSessionLocal() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise
