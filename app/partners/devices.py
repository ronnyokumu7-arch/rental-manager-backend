"""Partner remembered devices: the shared rules in app/services/remembered_devices.py
on the partners' own tables. Callers must already be inside the partner session.

GET    /partner/devices               your remembered devices
DELETE /partner/devices/{device_id}   forget one (ends its sessions)
"""
from datetime import datetime
from typing import List, Optional

from fastapi import APIRouter, Depends, Header, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import NotFoundError
from app.core.limiter import limiter
from app.core.login_codes import secret_stamp
from app.db.database import get_db
from app.partners.dependencies import get_current_partner
from app.partners.models import Partner, PartnerDevice, PartnerRefreshToken
from app.partners.security import as_utc, utcnow
from app.schemas.auth import DeviceOut
from app.services.remembered_devices import DeviceBook, hash_secret

book = DeviceBook(PartnerDevice, "partner_id", PartnerRefreshToken)

router = APIRouter(prefix="/partner", tags=["partner-devices"])


def account_stamp(partner: Partner) -> str:
    """Changes when the email or the password does, which forgets every device."""
    pwd = int(as_utc(partner.password_changed_at).timestamp()) if partner.password_changed_at else 0
    return secret_stamp(f"{(partner.email or '').lower()}|{pwd}")


async def list_active(db: AsyncSession, partner: Partner, now: datetime) -> List[PartnerDevice]:
    return await book.list_active(db, partner.id, account_stamp(partner), now)


async def find_active(db: AsyncSession, partner: Partner, raw: Optional[str], now: datetime) -> Optional[PartnerDevice]:
    return await book.find_active(db, partner.id, account_stamp(partner), raw, now)


async def remember(db: AsyncSession, partner: Partner, user_agent: Optional[str], ip: Optional[str], now: datetime):
    return await book.remember(db, partner.id, partner.tenant_id, account_stamp(partner), user_agent, ip, now)


@router.get("/devices", response_model=List[DeviceOut])
@limiter.limit("30/minute")
async def my_devices(
    request: Request,
    x_device_token: Optional[str] = Header(default=None, max_length=256),
    partner: Partner = Depends(get_current_partner),
    db: AsyncSession = Depends(get_db),
):
    current = hash_secret(x_device_token) if x_device_token else None
    return [
        DeviceOut(
            id=d.id,
            label=d.label,
            created_at=d.created_at,
            last_used_at=d.last_used_at,
            last_ip=d.last_ip,
            is_current=current is not None and d.token_hash == current,
        )
        for d in await list_active(db, partner, utcnow())
    ]


@router.delete("/devices/{device_id}", status_code=status.HTTP_204_NO_CONTENT)
@limiter.limit("20/minute")
async def forget_my_device(
    request: Request,
    device_id: int,
    partner: Partner = Depends(get_current_partner),
    db: AsyncSession = Depends(get_db),
):
    now = utcnow()
    device = next((d for d in await list_active(db, partner, now) if d.id == device_id), None)
    if device is None:
        raise NotFoundError(title="Device Not Found", message="That device was already removed. Refresh the list.")
    await book.remove(db, device, now)
    await db.commit()
    return None
