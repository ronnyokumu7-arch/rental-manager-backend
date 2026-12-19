"""
✅ CLIENT PORTAL AUTHENTICATION
Allows clients to log in using their phone number or ID number + password.
Issues a JWT scoped to their specific tenant.
"""
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security import create_access_token, verify_password
from app.db.database import get_db
from app.models.clients import Client
from app.schemas.client import ClientOut

router = APIRouter(prefix="/clients", tags=["client-portal-auth"])


class ClientLoginRequest(BaseModel):
    tenant_id: int
    login_identifier: str = Field(..., description="Phone number or National ID/Passport number")
    password: str


class ClientLoginResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    client: ClientOut


@router.post("/login", response_model=ClientLoginResponse)
async def client_login(
    payload: ClientLoginRequest,
    db: AsyncSession = Depends(get_db),
):
    # 1. Find the client within the specific tenant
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

    # 2. Validate existence and password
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
            detail="Portal access is not enabled for this account.",
        )

    # 3. Generate JWT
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

    # 4. Return token + full client object
    return {
        "access_token": access_token,
        "token_type": "bearer",
        "client": ClientOut.model_validate(client)
    }
