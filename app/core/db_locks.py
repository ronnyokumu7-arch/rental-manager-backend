"""Make two saves of the same thing wait for each other.

The lock is held until the transaction ends. It works for every kind of session,
public links included, because it doesn't touch a row.
"""
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession


async def hold(db: AsyncSession, name: str) -> None:
    """Wait for anyone else holding `name`, then hold it until commit or rollback."""
    await db.execute(select(func.pg_advisory_xact_lock(func.hashtextextended(name, 0))))


async def hold_car(db: AsyncSession, vehicle_id: int) -> None:
    """Taken before checking that a car is free, so only one booking can take its days."""
    await hold(db, f"car:{vehicle_id}")
