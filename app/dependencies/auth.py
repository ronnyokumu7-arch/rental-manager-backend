# app/dependencies/auth.py
"""
✅ Core authentication dependency — JWT validation + user/client state checks.

✅ ERROR SYSTEM: typed AppException subclasses (app.core.errors).
✅ SECURITY: WWW-Authenticate headers preserved on every 401 (RFC 7235).
✅ TENANT ISOLATION: staff and client tokens are NOT interchangeable.
   - Staff dependencies accept only staff tokens (sub_type missing or "staff").
   - Client dependencies require sub_type="client" and scope every query
     to the tenant_id carried in the signed token.
"""
from fastapi import Depends
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select

from app.core.errors import AuthenticationError, AuthorizationError
from app.core.security import decode_access_token
from app.core.session_keys import SID_CLAIM, session_is_live
from app.models.refresh_tokens import RefreshToken
from app.partners.security import token_issued_before_password_change
from app.db.database import get_db, set_rls_context
from app.models.users import User, UserRole
from app.models.clients import Client, ClientStatus

bearer_scheme = HTTPBearer(auto_error=False)

# ✅ RFC 7235 header preserved on all 401s
_WWW = {"WWW-Authenticate": "Bearer"}


# =============================================================================
# ✅ STAFF / USER AUTHENTICATION
# =============================================================================

async def _authenticate_user(
    credentials: HTTPAuthorizationCredentials | None,
    db: AsyncSession,
) -> User:
    """
    Core authentication dependency for staff/admin users.
    Validates JWT access token and returns the authenticated user.
    """
    # 1. Validate Bearer scheme
    if credentials is None or credentials.scheme.lower() != "bearer":
        raise AuthenticationError(
            title="Login Required",
            message="Please log in to continue.",
            headers=_WWW,
        )

    # 2. Decode and validate JWT
    payload = decode_access_token(credentials.credentials)
    if payload is None:
        raise AuthenticationError(
            message="Your session has expired. Please log in again.",
            headers=_WWW,
        )

    # 3. ✅ CRITICAL: Verify token type is 'access' (prevents refresh token misuse)
    token_type = payload.get("type")
    if token_type != "access":
        raise AuthenticationError(
            title="Login Required",
            message="Please log in again to continue.",
            headers=_WWW,
        )

    # 3b. ✅ CRITICAL: Only staff tokens may authenticate as staff (allow-list).
    # Client and partner tokens carry a CLIENT or PARTNER id in 'sub'; resolving
    # it as a USER id would impersonate whichever staff user shares that number.
    # Any future token kind is refused here until it is deliberately allowed.
    if payload.get("sub_type") not in (None, "staff"):
        raise AuthenticationError(
            title="Access Denied",
            message="This token is not valid for the staff dashboard.",
            headers=_WWW,
        )

    # 4. Extract user ID from 'sub' claim
    user_id = payload.get("sub")
    if user_id is None:
        raise AuthenticationError(
            message="Your session has expired. Please log in again.",
            headers=_WWW,
        )

    # 5. Convert to integer safely
    try:
        user_id_int = int(user_id)
    except (TypeError, ValueError):
        raise AuthenticationError(
            message="Your session has expired. Please log in again.",
            headers=_WWW,
        )

    # 6. Fetch user from database (async)
    await set_rls_context(db, public_user_id=user_id_int)
    result = await db.execute(select(User).where(User.id == user_id_int))
    user = result.scalar_one_or_none()

    # 7. ✅ CRITICAL: Validate user state (active AND not suspended)
    if not user:
        raise AuthenticationError(
            title="Account Unavailable",
            message="This account no longer exists. Please contact support.",
            headers=_WWW,
        )

    if not user.is_active:
        raise AuthenticationError(
            title="Account Inactive",
            message="Your account is inactive. Please contact your administrator.",
            headers=_WWW,
        )

    if user.is_suspended:
        raise AuthorizationError(
            title="Account Suspended",
            message="Your account is suspended. Please contact support.",
        )

    # A password change (or an admin signing them out everywhere) ends every
    # sign-in from before it, not just the refresh tokens.
    if token_issued_before_password_change(payload.get("iat"), user.sessions_valid_from):
        raise AuthenticationError(
            message="You were signed out. Please log in again.",
            headers=_WWW,
        )

    await set_rls_context(
        db,
        user_id=user.id,
        tenant_id=user.tenant_id,
        is_super_admin=user.role == UserRole.super_admin,
    )

    # The sign-in this token came from must still be live: signing out,
    # removing the device or "sign out everywhere" stops it straight away.
    # (Tokens from before sign-in keys existed have no "sid"; they run out
    # within the hour.)
    if SID_CLAIM in payload and not await session_is_live(db, RefreshToken, payload[SID_CLAIM]):
        raise AuthenticationError(
            message="You were signed out. Please log in again.",
            headers=_WWW,
        )

    return user


async def get_current_user(
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
    db: AsyncSession = Depends(get_db),
) -> User:
    return await _authenticate_user(credentials, db)


async def get_optional_current_user(
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
    db: AsyncSession = Depends(get_db),
) -> User | None:
    if credentials is None:
        return None
    return await _authenticate_user(credentials, db)


# =============================================================================
# ✅ CLIENT PORTAL AUTHENTICATION
# =============================================================================

async def _authenticate_client(
    credentials: HTTPAuthorizationCredentials | None,
    db: AsyncSession,
) -> Client:
    """
    Core authentication dependency for the Client Portal.
    Validates JWT access token and returns the authenticated client.
    """
    # 1. Validate Bearer scheme
    if credentials is None or credentials.scheme.lower() != "bearer":
        raise AuthenticationError(
            title="Login Required",
            message="Please log in to continue.",
            headers=_WWW,
        )

    # 2. Decode and validate JWT
    payload = decode_access_token(credentials.credentials)
    if payload is None:
        raise AuthenticationError(
            message="Your session has expired. Please log in again.",
            headers=_WWW,
        )

    # 3. ✅ CRITICAL: Verify token type AND sub_type (prevents staff token misuse)
    if payload.get("type") != "access":
        raise AuthenticationError(
            title="Login Required",
            message="Please log in again to continue.",
            headers=_WWW,
        )
    if payload.get("sub_type") != "client":
        raise AuthenticationError(
            title="Access Denied",
            message="This token is not valid for the client portal.",
            headers=_WWW,
        )

    # 4. Extract client ID and tenant ID from the signed claims
    client_id = payload.get("sub")
    token_tenant_id = payload.get("tenant_id")
    if client_id is None or token_tenant_id is None:
        raise AuthenticationError(
            message="Your session has expired. Please log in again.",
            headers=_WWW,
        )

    # 5. Convert to integers safely
    try:
        client_id_int = int(client_id)
        tenant_id_int = int(token_tenant_id)
    except (TypeError, ValueError):
        raise AuthenticationError(
            message="Your session has expired. Please log in again.",
            headers=_WWW,
        )

    # 6. ✅ Set RLS context BEFORE querying, scoped to the token's tenant,
    #    then fetch the client (also filtered by tenant for defense in depth).
    await set_rls_context(db, tenant_id=tenant_id_int)
    result = await db.execute(
        select(Client).where(
            Client.id == client_id_int,
            Client.tenant_id == tenant_id_int,
        )
    )
    client = result.scalar_one_or_none()

    # 7. ✅ CRITICAL: Validate client state
    if not client:
        raise AuthenticationError(
            title="Account Unavailable",
            message="This account no longer exists. Please contact the agency.",
            headers=_WWW,
        )

    # Signed out (or password changed) since this pass was issued: refuse it on every device.
    if token_issued_before_password_change(payload.get("iat"), client.sessions_valid_from):
        raise AuthenticationError(
            message="You were signed out. Please sign in again.",
            headers=_WWW,
        )

    if client.is_archived:
        raise AuthenticationError(
            title="Account Unavailable",
            message="This account has been archived. Please contact the agency.",
            headers=_WWW,
        )

    # ✅ Portal is open to pending + active clients (pending clients still need
    # to see their profile and verification status). Suspended/inactive are blocked.
    if client.status == ClientStatus.suspended:
        raise AuthorizationError(
            title="Account Suspended",
            message="Your account is suspended. Please contact the agency.",
        )
    if client.status == ClientStatus.inactive:
        raise AuthorizationError(
            title="Account Inactive",
            message="Your account is inactive. Please contact the agency.",
        )

    if not client.is_portal_user:
        raise AuthorizationError(
            title="Access Denied",
            message="Portal access is not enabled for this account.",
        )

    return client


async def get_current_client(
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
    db: AsyncSession = Depends(get_db),
) -> Client:
    """Dependency to inject the authenticated client into portal endpoints."""
    return await _authenticate_client(credentials, db)
