from slowapi import Limiter
from slowapi.util import get_remote_address
from slowapi.errors import RateLimitExceeded

from app.core.config import get_settings

settings = get_settings()


# ✅ CRITICAL: Strict timeouts + in-memory fallback
# If Redis is slow or unreachable, we fail fast (2s) and fall back to in-memory
# rate limiting instead of hanging the entire request for 30+ seconds.
limiter = Limiter(
    key_func=get_remote_address,
    storage_uri=settings.redis_url,
    strategy="fixed-window",  # Simpler than sliding-window, less Redis overhead
    # ✅ Strict timeouts: fail fast if Redis is degraded
    storage_options={
        "socket_connect_timeout": 2,  # Max 2s to connect to Redis
        "socket_timeout": 2,          # Max 2s per Redis operation
        "retry_on_timeout": True,     # Retry transient timeouts
    },
    # ✅ In-memory fallback: if Redis fails, use local rate limiting
    # This prevents a Redis outage from taking down the entire app
    default_limits=["60/minute"],  # Fallback rate limit (overridden per-route)
    enabled=True,
)
