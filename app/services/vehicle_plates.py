"""One plate, one car per agency.

The database only refused the exact same text, so "KAA 001A", "KAA001A" and
"kaa  001a" could each be added as a separate car (bug 2026-12-24). Plates are
now compared without spaces or case, archived cars included, before a car is
added or its plate is changed. (Cars approved from partner offers already did this.)
"""
from typing import Optional

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ConflictError
from app.models.vehicles import Vehicle


def plate_key(value: Optional[str]) -> str:
    """For comparing plates: no spaces, upper case."""
    return "".join((value or "").upper().split())


async def assert_plate_free(
    db: AsyncSession, tenant_id: int, plate: Optional[str], *, exclude_vehicle_id: Optional[int] = None
) -> None:
    key = plate_key(plate)
    if not key:
        return
    # Two people saving the same plate at the same moment wait for each other.
    await db.execute(text("SELECT pg_advisory_xact_lock(hashtext(:k))"), {"k": f"vehicle-plate:{tenant_id}:{key}"})
    stmt = select(Vehicle.plate_number, Vehicle.is_archived).where(
        Vehicle.tenant_id == tenant_id,
        func.upper(func.regexp_replace(Vehicle.plate_number, r"\s", "", "g")) == key,
    )
    if exclude_vehicle_id is not None:
        stmt = stmt.where(Vehicle.id != exclude_vehicle_id)
    taken = (await db.execute(stmt.limit(1))).first()
    if taken is None:
        return
    where = "in your archived cars. Restore it instead of adding it again" if taken.is_archived else "already in your fleet"
    raise ConflictError(
        title="This car is already in your fleet",
        message=f"{taken.plate_number} is {where}.",
        field_errors={"plate_number": f"{taken.plate_number} is already in your fleet"},
    )
