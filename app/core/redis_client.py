# app/core/redis_client.py
"""
Centralized Redis client with fail-safe connection logic.
Returns None when Redis is unavailable instead of raising exceptions.
"""
import logging
import time
from typing import Optional
from redis import asyncio as aioredis
from app.core.config import get_settings

logger = logging.getLogger(__name__)

_redis_client: Optional[aioredis.Redis] = None
_redis_available: bool = False
# While Redis is down, try it again at most this often.
RETRY_SECONDS = 30
_next_try: float = 0.0


async def init_redis() -> None:
    """Initialize Redis connection pool. Called once at startup."""
    global _redis_client, _redis_available, _next_try
    
    settings = get_settings()
    
    try:
        _redis_client = aioredis.from_url(
            settings.redis_url,
            encoding="utf-8",
            decode_responses=True,
            socket_connect_timeout=2,
            socket_timeout=2,
            retry_on_timeout=True,
        )
        # Test connection
        await _redis_client.ping()
        _redis_available = True
        logger.info("✅ Redis connected successfully")
    except Exception as e:
        logger.warning(f"⚠️ Redis unavailable: {e}. Cache operations will be no-ops.")
        # The client is kept: get_redis() tries it again, so Redis being down at
        # startup doesn't switch it off until the next restart.
        _redis_available = False
        _next_try = time.monotonic() + RETRY_SECONDS


async def get_redis() -> Optional[aioredis.Redis]:
    """
    Get Redis client. Returns None if Redis is unavailable.
    Callers must handle None gracefully (fail-open).
    A lost connection is tried again every RETRY_SECONDS, not only after a restart.
    """
    # ✅ FIX: global declaration MUST be at the top of the function,
    # BEFORE any read or write of the variable.
    global _redis_available, _next_try
    
    if _redis_client is None:
        return None
    if not _redis_available:
        if time.monotonic() < _next_try:
            return None
        _next_try = time.monotonic() + RETRY_SECONDS  # one caller tries, the rest carry on
    
    # Verify connection is still alive
    try:
        await _redis_client.ping()
        if not _redis_available:
            logger.info("✅ Redis is back")
            _redis_available = True
        return _redis_client
    except Exception as e:
        logger.warning(f"⚠️ Redis connection lost: {e}")
        _redis_available = False
        _next_try = time.monotonic() + RETRY_SECONDS
        return None


async def close_redis() -> None:
    """Gracefully close Redis connection."""
    global _redis_client, _redis_available
    if _redis_client:
        try:
            await _redis_client.close()
            logger.info("✅ Redis connection closed")
        except Exception as e:
            logger.warning(f"⚠️ Error closing Redis: {e}")
        finally:
            _redis_client = None
            _redis_available = False


def is_redis_available() -> bool:
    """Check if Redis is available (cached status, no ping)."""
    return _redis_available
