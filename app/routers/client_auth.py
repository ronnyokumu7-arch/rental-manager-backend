"""
✅ CLIENT PORTAL AUTHENTICATION
"""
import logging
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security import create_access_token, get_password_hash, verify_password
from app.db.database import get_db, set_rls_context, set_system_rls_context
from app.core.limiter import limiter
from app.models.clients import Client
from app.schemas.client import ClientOut

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/clients", tags=["client-portal-auth"])


class ClientLoginRequest(BaseModel):
    tenant_id: int = Field(...)
    login_identifier: str = Field(...)
    password: str


class PortalSetupRequest(BaseModel):
    token: str
    client_id: int
    tenant_id: int
    identifier: str = Field(...)
    password: str = Field(..., min_length=8, max_length=128)


class ClientLoginResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    client: ClientOut


@router.post("/login", response_model=ClientLoginResponse)
@limiter.limit("20/minute")
async def client_login(
    request: Request,
    payload: ClientLoginRequest,
    db: AsyncSession = Depends(get_db),
):
    """Authenticate a client and issue a portal JWT strictly scoped to their agency."""
    
    # Try tenant-scoped read first
    await set_rls_context(db, tenant_id=payload.tenant_id)
    stmt = select(Client).where(
        Client.tenant_id == payload.tenant_id,
        or_(
            Client.phone == payload.login_identifier,
            Client.id_number == payload.login_identifier,
        ),
        Client.is_archived == False,
    )
    result = await db.execute(stmt)
    client = result.scalars().first()

    logger.warning(
        "LOGIN tenant=%s identifier=%s rls_found=%s",
        payload.tenant_id, payload.login_identifier, client is not None,
    )

    # If RLS hid the row, retry with system context
    if client is None:
        await set_system_rls_context(db)
        result2 = await db.execute(stmt)
        client = result2.scalars().first()
        logger.warning(
            "LOGIN system_retry found=%s",
            client is not None,
        )

    if not client or not client.password_hash:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid login credentials",
            headers={"WWW-Authenticate": "Bearer"},
        )

    ok = verify_password(payload.password, client.password_hash)
    logger.warning("LOGIN password_match=%s", ok)
    if not ok:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid login credentials",
            headers={"WWW-Authenticate": "Bearer"},
        )

    if not client.is_portal_user:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Portal access is not enabled for this account.",
        )

    access_token = create_access_token(
        subject=str(client.id),
        claims={
            "tenant_id": client.tenant_id,
            "role": "client",
            "sub_type": "client",
        },
    )
    client.last_login_at = datetime.now(timezone.utc)
    await db.commit()

    # FastAPI will strictly serialize 'client' using the fixed ClientOut schema
    return {
        "access_token": access_token,
        "token_type": "bearer",
        "client": client,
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
    await set_rls_context(db, tenant_id=payload.tenant_id)
    result = await db.execute(select(Client).where(Client.id == payload.client_id))
    client = result.scalars().first()

    if not client or client.is_archived:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Client not found.")

    if client.is_portal_user:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="This account is already active. Please log in instead.",
        )

    if client.verification_token != payload.token:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid or expired setup link.")

    if not client.verification_expires_at or client.verification_expires_at < datetime.now(timezone.utc):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="This setup link has expired. Please request a new one from your agency.",
        )

    if payload.identifier != client.phone and payload.identifier != client.id_number:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="The Phone/ID number does not match our records for this invite.",
        )

    client.password_hash = get_password_hash(payload.password)
    client.is_portal_user = True
    client.verification_token = None
    client.verification_expires_at = None
    client.last_login_at = datetime.now(timezone.utc)
    await db.commit()

    access_token = create_access_token(
        subject=str(client.id),
        claims={
            "tenant_id": client.tenant_id,
            "role": "client",
            "sub_type": "client",
        },
    )
    
    # FastAPI will strictly serialize 'client' using the fixed ClientOut schema
    return {
        "access_token": access_token,
        "token_type": "bearer",
        "client": client,
    }
