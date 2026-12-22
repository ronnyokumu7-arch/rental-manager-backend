"""Sign-in history, shared by every kind of account (agency staff, partners).

Shown on My Profile so people can spot a sign-in that wasn't them. Recorded:
each successful sign-in (with a code, or straight in on a remembered device)
and each wrong password or code on a real account. Unknown emails are not
recorded: there is no account to show them to.

Each kind of account keeps its own table (separate identities); callers must
already have the account's RLS identity set. Rows are read-only once written.
"""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, List, Optional

from fastapi import Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.limiter import client_ip
from app.services.remembered_devices import device_label

SIGNED_IN = "signed_in"
WRONG_PASSWORD = "wrong_password"
WRONG_CODE = "wrong_code"

BY_CODE = "code"
BY_REMEMBERED_DEVICE = "remembered"

SHOWN_FOR = timedelta(days=90)
SHOWN_AT_MOST = 20


def request_ip(request: Request) -> Optional[str]:
    """The visitor's real address (Cloudflare-aware), trimmed to fit the column."""
    ip = client_ip(request)
    return ip[:45] if ip else None


class SignInBook:
    """Sign-in history for one table and its owner column."""

    def __init__(self, model: Any, owner_field: str):
        self.Model = model
        self.owner_field = owner_field

    def record(
        self,
        db: AsyncSession,
        request: Request,
        owner_id: int,
        tenant_id: Optional[int],
        outcome: str,
        now: datetime,
        method: Optional[str] = None,
    ) -> None:
        """Add a row to the open transaction; the caller commits."""
        row = self.Model(
            tenant_id=tenant_id,
            created_at=now,
            outcome=outcome,
            method=method if outcome == SIGNED_IN else None,
            label=device_label(request.headers.get("User-Agent")),
            ip=request_ip(request),
        )
        setattr(row, self.owner_field, owner_id)
        db.add(row)

    async def recent(self, db: AsyncSession, owner_id: int, now: datetime) -> List[Any]:
        owner = getattr(self.Model, self.owner_field)
        rows = await db.execute(
            select(self.Model)
            .where(owner == owner_id, self.Model.created_at > now - SHOWN_FOR)
            .order_by(self.Model.created_at.desc(), self.Model.id.desc())
            .limit(SHOWN_AT_MOST)
        )
        return list(rows.scalars().all())
