"""
✅ CLIENT PORTAL AUTHENTICATION

SECURITY NOTES
  * Login failures are indistinguishable (same message, same work done) whether
    the account is unknown, has no password, or the password is wrong.
  * Account-state errors (suspended / inactive / no portal access) are only
    revealed AFTER the password is verified.
  * Responses use PortalClientOut — no internal flags/notes reach the browser.
  * Everything is scoped to payload.tenant_id; a client can never be resolved
    outside the agency whose login page they used.
"""
import logging
import secrets
from datetime import datetime, timezone
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.limiter import limiter
from app.core.security import create_access_token, get_password_hash, verify_password
from app.db.database import get_db, set_rls_context, set_system_rls_context
from app.models.clients import Client, ClientStatus
from app.routers.client_portal import PortalClientOut
from app.services.client_identity import _phone_variants

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/clients", tags=["client-portal-auth"])

_INVALID_LOGIN = "Invalid login credentials"
_INVALID_SETUP = "Invalid or expired setup link."

# Hash used to burn the same CPU time when the account doesn't exist, so
# response time can't be used to discover which phone/ID numbers are registered.
_dummy_hash: Optional[str] = None


def _get_dummy_hash() -> str:
    global _dummy_hash
    if _dummy_hash is None:
        _dummy_hash = get_password_hash("dummy-password-for-timing-only")
    return _dummy_hash


class ClientLoginRequest(BaseModel):
    tenant_id: int = Field(...)
    login_identifier: str = Field(..., min_length=1, max_length=100)
    password: str = Field(..., min_length=1, max_length=128)


class PortalSetupRequest(BaseModel):
    token: str = Field(..., min_length=1, max_length=200)
    client_id: int
    tenant_id: int
    identifier: str = Field(..., min_length=1, max_length=100)
    password: str = Field(..., min_length=8, max_length=128)


class ClientLoginResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    client: PortalClientOut


def _unauthorized(detail: str) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail=detail,
        headers={"WWW-Authenticate": "Bearer"},
    )


def _issue_token(client: Client) -> str:
    return create_access_token(
        subject=str(client.id),
        claims={
            "tenant_id": client.tenant_id,
            "role": "client",
            "sub_type": "client",
        },
    )


@router.post("/login", response_model=ClientLoginResponse)
@limiter.limit("20/minute")
async def client_login(
    request: Request,
    payload: ClientLoginRequest,
    db: AsyncSession = Depends(get_db),
):
    """Authenticate a client and issue a portal JWT strictly scoped to their agency."""
    identifier = payload.login_identifier.strip()
    phones = set(_phone_variants(identifier)) | {identifier}
    id_number = identifier.upper()

    # Try tenant-scoped read first
    await set_rls_context(db, tenant_id=payload.tenant_id)
    stmt = select(Client).where(
        Client.tenant_id == payload.tenant_id,
        or_(Client.phone.in_(phones), Client.id_number == id_number),
        Client.is_archived == False,  # noqa: E712
    )
    client = (await db.execute(stmt)).scalars().first()

    # If RLS hid the row, retry with system context (still filtered by tenant_id)
    if client is None:
        await set_system_rls_context(db)
        client = (await db.execute(stmt)).scalars().first()

    logger.info("client_login tenant=%s found=%s", payload.tenant_id, client is not None)

    # Unknown account / no password: do the same hashing work, same answer.
    if client is None or not client.password_hash:
        verify_password(payload.password, _get_dummy_hash())
        raise _unauthorized(_INVALID_LOGIN)

    if not verify_password(payload.password, client.password_hash):
        logger.info("client_login password_mismatch tenant=%s client_id=%s", payload.tenant_id, client.id)
        raise _unauthorized(_INVALID_LOGIN)

    # ── Password is correct: now it's safe to explain account state ──────────
    if client.status == ClientStatus.suspended:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Your account is suspended. Please contact your agency.",
        )
    if client.status == ClientStatus.inactive:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Your account is inactive. Please contact your agency.",
        )
    if not client.is_portal_user:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Portal access is not enabled for this account.",
        )

    access_token = _issue_token(client)
    client.last_login_at = datetime.now(timezone.utc)

    # Serialize BEFORE commit, with the portal-safe schema.
    client_out = PortalClientOut.model_validate(client)
    await db.commit()

    return ClientLoginResponse(access_token=access_token, client=client_out)


@router.post("/setup-portal", response_model=ClientLoginResponse)
@limiter.limit("10/minute")
async def setup_portal_account(
    request: Request,
    payload: PortalSetupRequest,
    db: AsyncSession = Depends(get_db),
):
    """
    Validates an invite token, verifies client identity, sets password,
    and issues a JWT to auto-login the client.

    Every failure before the token is proven returns the SAME generic error,
    so client IDs can't be probed for existence or state.
    """
    await set_rls_context(db, tenant_id=payload.tenant_id)
    client = (
        await db.execute(
            select(Client).where(
                Client.id == payload.client_id,
                Client.tenant_id == payload.tenant_id,
            )
        )
    ).scalars().first()

    generic = HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=_INVALID_SETUP)

    if client is None or client.is_archived or not client.verification_token:
        raise generic

    # Constant-time comparison; never reveal which part failed.
    if not secrets.compare_digest(client.verification_token, payload.token):
        raise generic

    if not client.verification_expires_at or client.verification_expires_at < datetime.now(timezone.utc):
        raise generic

    if client.is_portal_user:
        raise generic  # already active: same answer as an invalid link

    # Token proven — this person holds a real invite. Specific help is now safe.
    identifier = payload.identifier.strip()
    phones = set(_phone_variants(identifier)) | {identifier}
    if client.phone not in phones and client.id_number != identifier.upper():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="The Phone/ID number does not match our records for this invite.",
        )

    if client.status == ClientStatus.suspended:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Your account is suspended. Please contact your agency.",
        )
    if client.status == ClientStatus.inactive:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Your account is inactive. Please contact your agency.",
        )

    client.password_hash = get_password_hash(payload.password)
    client.is_portal_user = True
    client.verification_token = None
    client.verification_expires_at = None
    client.last_login_at = datetime.now(timezone.utc)

    access_token = _issue_token(client)

    # Serialize BEFORE commit, with the portal-safe schema.
    client_out = PortalClientOut.model_validate(client)
    await db.commit()

    return ClientLoginResponse(access_token=access_token, client=client_out)
