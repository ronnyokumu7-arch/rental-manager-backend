from slowapi import Limiter
from slowapi.util import get_remote_address

from app.core.config import get_settings

settings = get_settings()

# If Redis is slow or unreachable, fail fast (2s), swallow the error, and fall
# back to in-memory limiting instead of returning a 500 or hanging the request.
limiter = Limiter(
    key_func=get_remote_address,
    storage_uri=settings.redis_url,
    strategy="fixed-window",
    storage_options={
        "socket_connect_timeout": 2,
        "socket_timeout": 2,
        "retry_on_timeout": True,
    },
    default_limits=["60/minute"],
    swallow_errors=True,
    in_memory_fallback_enabled=True,
    in_memory_fallback=["60/minute"],
    enabled=True,
)
