"""
✅ CLIENT PORTAL AUTHENTICATION

SECURITY NOTES
  * Login failures are indistinguishable (same message, same work done) whether
    the account is unknown, has no password, or the password is wrong.
  * Account-state errors (suspended / inactive / no portal access) are only
    revealed AFTER the password is verified.
  * Responses use PortalClientOut — no internal flags/notes reach the browser.
  * The only sign-in is email + password + an emailed code, like staff and
    partners (/clients/login/start → verify → complete); see
    app.services.client_login_codes. An agency's own link opens the same
    sign-in with that agency picked. Phone/ID sign-in was removed.
  * Portal setup (invite link) only sets the password; the client then signs
    in the normal way, so the first sign-in already proves the inbox.
  * Forgot password: a 1-hour emailed link per account; the same reply whether
    or not the email has an account.
"""
import logging
import secrets
from datetime import datetime, timedelta, timezone
from typing import Literal, Optional

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request, status
from pydantic import BaseModel, EmailStr, Field, field_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.brand import app_url
from app.core.config import get_settings
from app.core.limiter import limiter
from app.core.security import create_access_token, decode_access_token, get_password_hash
from app.db.database import get_db, set_rls_context, set_system_rls_context
from app.models.clients import Client, ClientStatus
from app.core.errors import NotFoundError
from app.models.tenant_profile import TenantProfile
from app.models.tenants import Tenant
from app.routers.client_portal import PortalClientOut
from app.services import client_login_codes as codes
from app.partners.security import new_opaque_token, tokens_match, validate_password_strength
from app.services._email.agency import agency_for_email
from app.services._email.client_portal import send_client_login_code, send_client_password_reset

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/clients", tags=["client-portal-auth"])

settings = get_settings()
_INVALID_SETUP = "Invalid or expired setup link."
RESET_TTL = timedelta(hours=1)
_RESET_REPLY = {
    "type": "info",
    "title": "Check Your Email",
    "message": "If that email has a client portal account, we've sent a reset link.",
}


class PortalSetupRequest(BaseModel):
    token: str = Field(..., min_length=1, max_length=200)
    client_id: int
    tenant_id: int
    password: str = Field(..., min_length=8, max_length=128)

    @field_validator("password")
    @classmethod
    def _strong(cls, value: str) -> str:
        return validate_password_strength(value)


class PortalSetupDone(BaseModel):
    """Setup only sets the password; the client then signs in with this email (and a code)."""
    email: str
    tenant_id: int


class ForgotPasswordRequest(BaseModel):
    email: EmailStr


class ResetPasswordRequest(BaseModel):
    email: EmailStr
    token: str = Field(..., min_length=32, max_length=128)
    new_password: str = Field(..., min_length=8, max_length=128)

    @field_validator("new_password")
    @classmethod
    def _strong(cls, value: str) -> str:
        return validate_password_strength(value)


class ClientLoginResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    client: PortalClientOut


# How long a portal pass lasts. There is no refresh, so this is how long a client
# stays signed in: 12 hours, or 30 days on a device they chose to remember. Signing
# out, "sign out everywhere" and a password change still end it at once (the
# sessions_valid_from check on every request).
CLIENT_PASS_HOURS = 12
CLIENT_REMEMBERED_PASS_DAYS = 30
REMEMBERED_CLAIM = "rem"


def issue_client_token(client: Client, remembered: bool = False) -> str:
    """The portal pass. `remembered` (a device the client chose to remember) makes it last 30 days."""
    claims = {
        "tenant_id": client.tenant_id,
        "role": "client",
        "sub_type": "client",
    }
    if remembered:
        claims[REMEMBERED_CLAIM] = 1
    return create_access_token(
        subject=str(client.id),
        claims=claims,
        expires=timedelta(days=CLIENT_REMEMBERED_PASS_DAYS) if remembered else timedelta(hours=CLIENT_PASS_HOURS),
    )


def pass_was_remembered(request: Request) -> bool:
    """Whether the pass on this request is a remembered-device one (so a new pass keeps its length)."""
    auth = request.headers.get("authorization", "")
    payload = decode_access_token(auth[7:]) if auth.lower().startswith("bearer ") else None
    return bool(payload and payload.get(REMEMBERED_CLAIM) == 1)


async def _finish_login(db: AsyncSession, client: Client, remembered: bool = False) -> ClientLoginResponse:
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

    access_token = issue_client_token(client, remembered)
    client.last_login_at = datetime.now(timezone.utc)

    # Serialize BEFORE commit, with the portal-safe schema.
    client_out = PortalClientOut.model_validate(client)
    await db.commit()

    return ClientLoginResponse(access_token=access_token, client=client_out)


@router.post("/setup-portal", response_model=PortalSetupDone)
@limiter.limit("10/minute")
async def setup_portal_account(
    request: Request,
    payload: PortalSetupRequest,
    db: AsyncSession = Depends(get_db),
):
    """
    Validates an invite token and sets the password. No pass is issued here:
    the client signs in next with their email, the new password and a code.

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
    if not (client.email or "").strip():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Your agency hasn't added your email address yet. Ask them to add it and send a new invite.",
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
    client.sessions_valid_from = datetime.now(timezone.utc)  # a new password ends any older portal pass
    email, tenant_id = client.email.strip().lower(), client.tenant_id
    await db.commit()
    logger.info("client_portal_setup client_id=%s tenant_id=%s", client.id, tenant_id)
    return PortalSetupDone(email=email, tenant_id=tenant_id)


# ─── Forgot password ─────────────────────────────────────────────────────────

@router.post("/password/forgot")
@limiter.limit(lambda: f"{settings.password_reset_rate_limit}/{settings.password_reset_rate_window}second")
async def forgot_password(
    request: Request,
    payload: ForgotPasswordRequest,
    background: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
):
    """Emails a 1-hour reset link for each portal account with this email.
    Same reply whether or not one exists; emails go out after the response."""
    await set_system_rls_context(db)
    accounts = await codes.portal_accounts_for_email(db, payload.email)
    now = datetime.now(timezone.utc)
    sends = []
    for client in accounts:
        if client.status in (ClientStatus.suspended, ClientStatus.inactive):
            continue
        raw, token_hash = new_opaque_token()
        client.password_reset_token_hash = token_hash
        client.password_reset_expires_at = now + RESET_TTL
        agency = await agency_for_email(db, client.tenant_id)
        link = app_url(f"/client/reset-password?email={client.email.strip().lower()}&token={raw}")
        sends.append((client.email, client.full_name or "there", agency, link))
    await db.commit()
    for args in sends:
        background.add_task(send_client_password_reset, *args)
    logger.info("client_password_forgot accounts=%s", len(sends))
    return _RESET_REPLY


@router.post("/password/reset")
@limiter.limit("5/minute")
async def reset_password(
    request: Request,
    payload: ResetPasswordRequest,
    db: AsyncSession = Depends(get_db),
):
    """Sets the new password from the emailed link and signs the client out everywhere."""
    invalid = HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST,
        detail="This reset link is invalid or has expired. Please request a new one.",
    )
    await set_system_rls_context(db)
    now = datetime.now(timezone.utc)
    match = next(
        (
            c for c in await codes.portal_accounts_for_email(db, payload.email)
            if tokens_match(payload.token, c.password_reset_token_hash)
            and c.password_reset_expires_at is not None
            and c.password_reset_expires_at > now
        ),
        None,
    )
    if match is None:
        raise invalid
    if match.status in (ClientStatus.suspended, ClientStatus.inactive):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Your account is on hold. Please contact your agency.",
        )
    match.password_hash = get_password_hash(payload.new_password)
    match.password_reset_token_hash = None
    match.password_reset_expires_at = None
    match.sessions_valid_from = now  # every device signs in again
    await db.commit()
    logger.info("client_password_reset client_id=%s tenant_id=%s", match.id, match.tenant_id)
    return {
        "type": "success",
        "title": "Password Updated",
        "message": "Your password was changed and you were signed out everywhere. Sign in with your new password.",
    }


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
    # This browser's remembered-device token, if it has one: checked here, and a
    # valid one makes the pass last 30 days instead of 12 hours.
    device_token: Optional[str] = Field(default=None, max_length=64)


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
    """Step 3. Opens the chosen agency's account (account-state checks, then the portal pass)."""
    client, remembered = await codes.complete_login(db, payload.ticket, payload.tenant_id, payload.device_token)
    return await _finish_login(db, client, remembered)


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
