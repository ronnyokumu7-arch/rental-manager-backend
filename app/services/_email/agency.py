"""The agency details an email to its client carries: its name, and how to reach it."""
import logging
from datetime import date, datetime
from typing import Optional, Union
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.tenant_profile import TenantProfile
from app.models.tenants import Tenant
from app.services._email.templates import Agency

logger = logging.getLogger(__name__)


async def agency_for_email(db: AsyncSession, tenant_id: int, fallback_name: Optional[str] = None) -> Agency:
    """The agency name, and the phone and email from its company profile (else its account).

    Never fails: if the details can't be read, the email still goes, with the name only
    (fallback_name if given, else "your agency")."""
    try:
        async with db.begin_nested():
            row = (
                await db.execute(
                    select(Tenant.name, Tenant.phone_number, Tenant.email,
                           TenantProfile.company_name, TenantProfile.phone, TenantProfile.email)
                    .outerjoin(TenantProfile, TenantProfile.tenant_id == Tenant.id)
                    .where(Tenant.id == tenant_id)
                )
            ).first()
    except Exception:  # an email must never break the action that sends it
        logger.warning("agency_for_email: details unreadable tenant_id=%s", tenant_id, exc_info=True)
        row = None
    if not row:
        return Agency(fallback_name or "your agency")
    name, phone, email, profile_name, profile_phone, profile_email = row
    return Agency(
        name=(name or profile_name or "your agency").strip(),
        phone=(profile_phone or phone or None),
        email=(profile_email or email or None),
    )


_NAIROBI = ZoneInfo("Africa/Nairobi")


def email_when(value: Optional[Union[datetime, date]], with_time: bool = True) -> str:
    """'26 Dec 2026, 10:00' in Kenyan time (or '26 Dec 2026'). Empty for no date."""
    if value is None:
        return ""
    if isinstance(value, datetime):
        local = value.astimezone(_NAIROBI) if value.tzinfo else value
        day = f"{local.day} {local:%b %Y}"
        return f"{day}, {local:%H:%M}" if with_time else day
    return f"{value.day} {value:%b %Y}"
