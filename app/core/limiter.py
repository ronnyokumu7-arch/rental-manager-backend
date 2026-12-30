import ipaddress

from fastapi.security import HTTPBearer
from slowapi import Limiter
from slowapi.util import get_remote_address
from starlette.requests import Request

from app.core.config import get_settings
from app.core.security import decode_access_token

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


def _needs_sign_in(request: Request) -> bool:
    """Whether the route being called asks for a staff, client or partner sign-in."""
    todo = [getattr(request.scope.get("route"), "dependant", None)]
    while todo:
        dependant = todo.pop()
        if dependant is None:
            continue
        if isinstance(dependant.call, HTTPBearer):
            return True
        todo.extend(dependant.dependencies)
    return False


def caller_key(request: Request) -> str:
    """
    Who a rate limit counts: the person on signed-in routes, the visitor's
    address everywhere else.

    Colleagues in one office share an internet address, so counting signed-in
    work per address let them block each other. Public routes (sign-in, codes,
    shared links, forms) always count per address, even when a token is sent,
    so a token can't be used to get around their limits. Only a token we
    signed counts as a person; anything else falls back to the address.
    """
    scheme, _, token = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() == "bearer" and token and _needs_sign_in(request):
        claims = decode_access_token(token.strip())
        if claims:
            # Staff, client and partner ids are separate number series.
            return f"{claims.get('sub_type') or 'staff'}:{claims['sub']}"
    return client_ip(request)


# If Redis is slow or unreachable, fail fast (2s), swallow the error, and fall
# back to in-memory limiting instead of returning a 500 or hanging the request.
limiter = Limiter(
    key_func=caller_key,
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
