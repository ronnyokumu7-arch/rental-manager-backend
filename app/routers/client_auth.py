"""
✅ CLIENT PORTAL AUTHENTICATION

SECURITY NOTES
  * Login failures are indistinguishable (same message, same work done) whether
    the account is unknown, has no password, or the password is wrong.
  * Account-state errors (suspended / inactive / no portal access) are only
    revealed AFTER the password is verified.
  * Responses use PortalClientOut — no internal flags/notes reach the browser.
  * Agency link login (/clients/login) is scoped to payload.tenant_id; a
    client can never be resolved outside the agency whose link they used.
  * Shared login (/clients/login/start → verify → complete) proves an email
    address with a one-time code first; see app.services.client_login_codes.
"""
import logging
import secrets
from datetime import datetime, timezone
from typing import Literal, Optional

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request, status
from pydantic import BaseModel, EmailStr, Field
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.limiter import limiter
from app.core.security import create_access_token, get_password_hash, verify_password
from app.db.database import get_db, set_rls_context, set_system_rls_context
from app.models.clients import Client, ClientStatus
from app.core.errors import NotFoundError
from app.models.tenant_profile import TenantProfile
from app.models.tenants import Tenant
from app.routers.client_portal import PortalClientOut
from app.services import client_login_codes as codes
from app.services._email.client_portal import send_client_login_code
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

    return await _finish_login(db, client)


async def _finish_login(db: AsyncSession, client: Client) -> ClientLoginResponse:
    """Password is proven: explain account state, then issue the portal token."""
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


# ─── SHARED LOGIN LINK (/client/login) ──────────────────────────────────────

class LoginStartRequest(BaseModel):
    email: EmailStr
    password: str = Field(..., min_length=1, max_length=128)
    # A remembered browser sends the token it was given after a code.
    device_token: Optional[str] = Field(default=None, max_length=64)


class AgencyChoiceOut(BaseModel):
    tenant_id: int
    name: str
    logo_url: Optional[str] = None


class LoginStartResponse(BaseModel):
    # "code_sent": enter the emailed code (challenge_id).
    # "ready": this device is remembered; choose an agency with the ticket.
    status: Literal["code_sent", "ready"]
    challenge_id: Optional[str] = None
    ticket: Optional[str] = None
    agencies: Optional[list[AgencyChoiceOut]] = None
    message: Optional[str] = None


class LoginVerifyRequest(BaseModel):
    challenge_id: str = Field(..., min_length=10, max_length=64)
    code: str = Field(..., pattern=r"^\s*\d{6}\s*$")
    remember_device: bool = False


class LoginVerifyResponse(BaseModel):
    ticket: str
    agencies: list[AgencyChoiceOut]
    device_token: Optional[str] = None


class LoginCompleteRequest(BaseModel):
    ticket: str = Field(..., min_length=10, max_length=64)
    tenant_id: int


class AgencyBrandOut(BaseModel):
    name: str
    logo_url: Optional[str] = None


def _agencies_out(agencies) -> list[AgencyChoiceOut]:
    return [AgencyChoiceOut(tenant_id=a.tenant_id, name=a.name, logo_url=a.logo_url) for a in agencies]


@router.post("/login/start", response_model=LoginStartResponse)
@limiter.limit("10/minute")
async def start_shared_login(
    request: Request,
    payload: LoginStartRequest,
    background: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
):
    """
    Step 1. Email + password. Wrong → one plain error. Right → a code is
    emailed (after the response), unless this browser is remembered.
    """
    result = await codes.start_login(db, payload.email, payload.password, payload.device_token)
    if result.ticket is not None:
        logger.info("client_shared_login_start remembered_device=1")
        return LoginStartResponse(status="ready", ticket=result.ticket, agencies=_agencies_out(result.agencies))
    item = result.code_to_send
    background.add_task(send_client_login_code, item.email, item.code, codes.CODE_TTL_MINUTES)
    logger.info("client_shared_login_start code_sent=1")
    return LoginStartResponse(
        status="code_sent",
        challenge_id=result.challenge_id,
        message=f"We've emailed you a code. It expires in {codes.CODE_TTL_MINUTES} minutes.",
    )


@router.post("/login/verify", response_model=LoginVerifyResponse)
@limiter.limit("20/minute")
async def verify_shared_login(
    request: Request,
    payload: LoginVerifyRequest,
    db: AsyncSession = Depends(get_db),
):
    """Step 2. The emailed code; optionally remember this device for 30 days."""
    ticket, agencies, device_token = await codes.verify_login_code(
        db, payload.challenge_id, payload.code.strip(), payload.remember_device,
    )
    return LoginVerifyResponse(ticket=ticket, agencies=_agencies_out(agencies), device_token=device_token)


@router.post("/login/complete", response_model=ClientLoginResponse)
@limiter.limit("20/minute")
async def complete_shared_login(
    request: Request,
    payload: LoginCompleteRequest,
    db: AsyncSession = Depends(get_db),
):
    """Step 3. The chosen agency, then the same login as the agency link."""
    client = await codes.complete_login(db, payload.ticket, payload.tenant_id)
    return await _finish_login(db, client)


@router.get("/login/agency/{tenant_id}", response_model=AgencyBrandOut)
@limiter.limit("30/minute")
async def agency_login_brand(
    request: Request,
    tenant_id: int,
    db: AsyncSession = Depends(get_db),
):
    """Name and logo for an agency's own login link. Nothing else."""
    await set_system_rls_context(db)
    row = (await db.execute(
        select(Tenant.name, TenantProfile.logo_url)
        .outerjoin(TenantProfile, TenantProfile.tenant_id == Tenant.id)
        .where(Tenant.id == tenant_id, Tenant.is_archived.is_(False))
    )).first()
    if row is None:
        raise NotFoundError(title="Agency Not Found", message="We couldn't find this agency's login page.")
    return AgencyBrandOut(name=row.name, logo_url=row.logo_url)
