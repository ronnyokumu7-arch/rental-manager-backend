"""
✅ CLIENT PORTAL AUTHENTICATION
Allows clients to log in using their phone number or ID number + password.
Issues a JWT scoped to their specific tenant.
✅ PORTAL SETUP: Allows existing clients to activate their portal account 
via a secure, time-limited invite token.
"""
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security import create_access_token, get_password_hash, verify_password
from app.db.database import get_db, set_rls_context
from app.core.limiter import limiter
from app.models.clients import Client
from app.schemas.client import ClientOut

router = APIRouter(prefix="/clients", tags=["client-portal-auth"])


# ─── Schemas ─────────────────────────────────────────────────────────────────

class ClientLoginRequest(BaseModel):
    tenant_id: int = Field(..., description="The specific Agency/Tenant ID")
    login_identifier: str = Field(..., description="Phone number or National ID/Passport number")
    password: str


class PortalSetupRequest(BaseModel):
    """Payload for activating a portal account via an invite link."""
    token: str
    client_id: int
    tenant_id: int
    identifier: str = Field(..., description="Phone number or National ID/Passport number to verify identity")
    password: str = Field(..., min_length=8, max_length=128)


class ClientLoginResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    client: ClientOut


# ─── Endpoints ───────────────────────────────────────────────────────────────

@router.post("/login", response_model=ClientLoginResponse)
@limiter.limit("20/minute")
async def client_login(
    request: Request,
    payload: ClientLoginRequest,
    db: AsyncSession = Depends(get_db),
):
    """Authenticate a client and issue a portal JWT strictly scoped to their agency."""
    
    # 1. Set RLS context so the database strictly isolates this agency's data
    await set_rls_context(db, tenant_id=payload.tenant_id)

    # 2. Find the client within the specific tenant
    stmt = select(Client).where(
        Client.tenant_id == payload.tenant_id,
        or_(
            Client.phone == payload.login_identifier,
            Client.id_number == payload.login_identifier
        ),
        Client.is_archived == False,
    )
    result = await db.execute(stmt)
    client = result.scalars().first()

    # 3. Validate existence and password (Generic error to prevent user enumeration)
    if not client or not client.password_hash:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid login credentials",
            headers={"WWW-Authenticate": "Bearer"},
        )

    if not verify_password(payload.password, client.password_hash):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid login credentials",
            headers={"WWW-Authenticate": "Bearer"},
        )

    if not client.is_portal_user:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Portal access is not enabled for this account. Please use your invite link to activate.",
        )

    # 4. Generate JWT scoped to the SPECIFIC tenant
    access_token = create_access_token(
        subject=str(client.id),
        claims={
            "tenant_id": client.tenant_id,
            "role": "client",
            "sub_type": "client"
        }
    )

    client.last_login_at = datetime.now(timezone.utc)
    await db.commit()

    # 5. Return token + full client object
    return {
        "access_token": access_token,
        "token_type": "bearer",
        "client": ClientOut.model_validate(client)
    }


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
    """
    # 1. Set RLS context for the specific tenant
    await set_rls_context(db, tenant_id=payload.tenant_id)

    # 2. Fetch client by ID
    result = await db.execute(select(Client).where(Client.id == payload.client_id))
    client = result.scalars().first()

    if not client or client.is_archived:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Client not found.")

    if client.is_portal_user:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, 
            detail="This account is already active. Please log in instead."
        )

    # 3. Validate Token and Expiry
    if client.verification_token != payload.token:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid or expired setup link.")
    
    if not client.verification_expires_at or client.verification_expires_at < datetime.now(timezone.utc):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, 
            detail="This setup link has expired. Please request a new one from your agency."
        )

    # 4. Verify Identity (Phone or ID must match the client record)
    if payload.identifier != client.phone and payload.identifier != client.id_number:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, 
            detail="The Phone/ID number does not match our records for this invite."
        )

    # 5. Set Password and Activate Portal
    client.password_hash = get_password_hash(payload.password)
    client.is_portal_user = True
    client.verification_token = None  # Invalidate single-use token
    client.verification_expires_at = None
    client.last_login_at = datetime.now(timezone.utc)
    
    await db.commit()

    # 6. Issue JWT and Return
    access_token = create_access_token(
        subject=str(client.id),
        claims={
            "tenant_id": client.tenant_id,
            "role": "client",
            "sub_type": "client"
        }
    )

    return {
        "access_token": access_token,
        "token_type": "bearer",
        "client": ClientOut.model_validate(client)
    }
