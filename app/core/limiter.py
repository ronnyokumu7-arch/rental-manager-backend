import ipaddress

from slowapi import Limiter
from slowapi.util import get_remote_address
from starlette.requests import Request

from app.core.config import get_settings

settings = get_settings()


def client_ip(request: Request) -> str:
    """
    The visitor's own address, so each visitor gets their own rate limit.

    Production runs behind Cloudflare (Render's edge), so the socket address
    is a proxy shared by every visitor. Cloudflare sets CF-Connecting-IP to the
    real visitor address and overwrites any value the visitor sends, so it is
    the one header safe to trust. X-Forwarded-For and True-Client-IP are not
    used: a visitor can set those themselves. Anything else (local runs,
    tests) falls back to the socket address.
    """
    value = request.headers.get("cf-connecting-ip", "").strip()
    if value:
        try:
            return str(ipaddress.ip_address(value))
        except ValueError:
            pass
    return get_remote_address(request)

# If Redis is slow or unreachable, fail fast (2s), swallow the error, and fall
# back to in-memory limiting instead of returning a 500 or hanging the request.
limiter = Limiter(
    key_func=client_ip,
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
