"""FastAPI dependency that authenticates partner requests.

Only tokens with ``sub_type == "partner"`` are accepted. The database session
is switched to the partner identity (partner_id + partner_tenant_id ONLY), so
from here on RLS confines every query to this partner's own rows.
"""
from fastapi import Depends
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import AuthenticationError, AuthorizationError
from app.core.security import decode_access_token
from app.core.session_keys import SID_CLAIM, session_is_live
from app.db.database import get_db, set_rls_context
from app.models.tenants import Tenant
from app.partners.models import Partner, PartnerRefreshToken
from app.partners.security import PARTNER_SUB_TYPE, token_issued_before_password_change

_bearer = HTTPBearer(auto_error=False)
_WWW = {"WWW-Authenticate": "Bearer"}


def _expired() -> AuthenticationError:
    return AuthenticationError(message="Your session has expired. Please log in again.", headers=_WWW)


_NO_SID = object()


def token_session_key(credentials: HTTPAuthorizationCredentials):
    """The token's "sid" claim, or _NO_SID if it has none (an older token).
    Only called after partner_claims() has validated the token."""
    payload = decode_access_token(credentials.credentials) or {}
    return payload[SID_CLAIM] if SID_CLAIM in payload else _NO_SID


def partner_claims(credentials: HTTPAuthorizationCredentials | None) -> tuple[int, int, int | None]:
    """Validate the bearer token and return (partner_id, partner_tenant_id, issued_at).

    Raises before any database access, so non-partner tokens never reach a query.
    """
    if credentials is None or credentials.scheme.lower() != "bearer":
        raise AuthenticationError(title="Login Required", message="Please log in to continue.", headers=_WWW)

    payload = decode_access_token(credentials.credentials)
    if payload is None or payload.get("type") != "access":
        raise _expired()

    if payload.get("sub_type") != PARTNER_SUB_TYPE:
        raise AuthenticationError(
            title="Access Denied",
            message="This sign-in isn't valid for the partner portal.",
            headers=_WWW,
        )

    try:
        partner_id = int(payload["sub"])
        partner_tenant_id = int(payload["partner_tenant_id"])
    except (KeyError, TypeError, ValueError):
        raise _expired()

    issued_at = payload.get("iat")
    return partner_id, partner_tenant_id, int(issued_at) if issued_at is not None else None


async def get_current_partner(
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer),
    db: AsyncSession = Depends(get_db),
) -> Partner:
    partner_id, partner_tenant_id, issued_at = partner_claims(credentials)

    await set_rls_context(db, partner_id=partner_id, partner_tenant_id=partner_tenant_id)
    partner = (
        await db.execute(
            select(Partner).where(Partner.id == partner_id, Partner.tenant_id == partner_tenant_id)
        )
    ).scalar_one_or_none()

    if partner is None:
        raise AuthenticationError(
            title="Account Unavailable",
            message="This account no longer exists. Please contact your agency.",
            headers=_WWW,
        )
    if token_issued_before_password_change(issued_at, partner.password_changed_at):
        raise _expired()
    if not partner.is_active:
        raise AuthenticationError(
            title="Account Inactive",
            message="Your partner account is inactive. Please contact your agency.",
            headers=_WWW,
        )
    if partner.is_suspended:
        raise AuthorizationError(
            title="Account Suspended",
            message="Your partner account is suspended. Please contact your agency.",
        )

    agency_active = (
        await db.execute(select(Tenant.is_active).where(Tenant.id == partner_tenant_id))
    ).scalar_one_or_none()
    if not agency_active:
        raise AuthorizationError(
            title="Agency Unavailable",
            message="Your agency's account is not active right now. Please contact them.",
        )

    # The sign-in this token came from must still be live: signing out or
    # removing the device stops it straight away. (Tokens from before sign-in
    # keys existed have no "sid"; they run out within the hour.)
    sid = token_session_key(credentials)
    if sid is not _NO_SID and not await session_is_live(db, PartnerRefreshToken, sid):
        raise AuthenticationError(message="You were signed out. Please sign in again.", headers=_WWW)

    return partner
