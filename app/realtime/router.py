# app/realtime/router.py
"""Live change streams (Server-Sent Events) for every kind of viewer.

  GET /live/staff                    agency staff and platform admins (Bearer)
  GET /live/client                   client portal (Bearer, client token)
  GET /live/partner                  partner portal (Bearer, partner token)
  GET /live/public/{doc}/{token}     a shared contract, invoice or quotation link

Each stream sends `data: {"changes": [{"k": "bookings", "id": 12}, ...]}` when
something its viewer may see was saved, `data: {"resync": true}` when the
viewer should re-read everything, and a comment line every 20s to keep proxies
from closing it. A signed-in stream ends when its access token expires; the
screen reconnects with a fresh one. Notices name what changed, never its data.

Authentication uses its own short database session that is closed before
streaming starts, so an open stream never holds a pooled connection.
"""
from __future__ import annotations

import asyncio
import json
import time
from typing import Any, AsyncIterator, Callable

from fastapi import APIRouter, Depends, Request
from fastapi.responses import StreamingResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import select

from app.core.errors import NotFoundError
from app.core.limiter import limiter
from app.core.security import decode_access_token
from app.db.database import AsyncSessionLocal
from app.realtime.hub import Notice, Subscriber, hub

router = APIRouter(prefix="/live", tags=["live"])
_bearer = HTTPBearer(auto_error=False)

_HEARTBEAT_SECONDS = 20
# Notices arriving close together go out as one message.
_BATCH_WINDOW_SECONDS = 0.3
_MAX_STREAM_SECONDS = 60 * 60

# Kinds that hang off a booking: a client or a shared link hears about them by booking.
_BOOKING_CHILDREN = {"bookings", "contracts", "invoices", "quotations", "payments"}


# ── who may hear what ────────────────────────────────────────────────────
def staff_filter(tenant_id: int | None, is_platform_admin: bool) -> Callable[[Notice], bool]:
    if is_platform_admin:
        return lambda n: True
    return lambda n: n.get("t") == tenant_id


def client_filter(tenant_id: int, client_id: int, booking_ids: set[int]) -> Callable[[Notice], bool]:
    def wants(n: Notice) -> bool:
        if n.get("t") != tenant_id:
            return False
        if n.get("k") == "clients":
            return n.get("id") == client_id
        if n.get("c") == client_id:
            if n.get("k") == "bookings" and n.get("id") is not None:
                booking_ids.add(n["id"])  # a new booking of theirs: follow its documents too
            return True
        if n.get("k") in _BOOKING_CHILDREN and n.get("b") in booking_ids:
            return True
        if n.get("k") == "bookings" and n.get("id") in booking_ids:
            return True
        return n.get("k") == "tenant"
    return wants


def partner_filter(tenant_id: int, partner_id: int) -> Callable[[Notice], bool]:
    def wants(n: Notice) -> bool:
        if n.get("t") != tenant_id:
            return False
        if n.get("k") == "partners":
            return n.get("id") == partner_id
        return n.get("p") == partner_id or n.get("k") == "tenant"
    return wants


def document_filter(
    tenant_id: int, kind: str, doc_id: int, booking_id: int | None, client_id: int | None = None
) -> Callable[[Notice], bool]:
    def wants(n: Notice) -> bool:
        if n.get("t") != tenant_id:
            return False
        if n.get("k") == kind and n.get("id") == doc_id:
            return True
        if n.get("k") == "tenant":
            return True  # the agency's name, logo or terms on the page
        if n.get("k") == "clients":
            return client_id is not None and n.get("id") == client_id
        if booking_id is None:
            return False
        if n.get("k") == "bookings":
            return n.get("id") == booking_id
        return n.get("k") in _BOOKING_CHILDREN and n.get("b") == booking_id
    return wants


# ── the stream itself ────────────────────────────────────────────────────
def _event(body: dict[str, Any]) -> str:
    return f"data: {json.dumps(body, separators=(',', ':'))}\n\n"


async def _events(request: Request, subscriber: Subscriber, ends_at: float) -> AsyncIterator[str]:
    hub.add(subscriber)
    try:
        yield "retry: 3000\n\n"
        yield _event({"ready": True})
        while True:
            if await request.is_disconnected():
                return
            remaining = ends_at - time.time()
            if remaining <= 0:
                yield _event({"expired": True})
                return
            try:
                first = await asyncio.wait_for(subscriber.queue.get(), timeout=min(_HEARTBEAT_SECONDS, remaining))
            except asyncio.TimeoutError:
                yield ": ping\n\n"
                continue
            await asyncio.sleep(_BATCH_WINDOW_SECONDS)
            batch = [first]
            while not subscriber.queue.empty():
                batch.append(subscriber.queue.get_nowait())
            if any(n.get("k") == "*" for n in batch) or subscriber.resync:
                subscriber.resync = False
                yield _event({"resync": True})
                continue
            unique = {(n["k"], n.get("id")): {"k": n["k"], "id": n.get("id")} for n in batch}
            yield _event({"changes": list(unique.values())})
    finally:
        hub.remove(subscriber)


def _respond(request: Request, wants: Callable[[Notice], bool], ends_at: float) -> StreamingResponse:
    return StreamingResponse(
        _events(request, Subscriber(wants=wants), ends_at),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no", "Connection": "keep-alive"},
    )


def _token_end(credentials: HTTPAuthorizationCredentials | None) -> float:
    payload = decode_access_token(credentials.credentials) if credentials else None
    exp = (payload or {}).get("exp")
    return min(float(exp), time.time() + _MAX_STREAM_SECONDS) if exp else time.time() + 15 * 60


# ── endpoints ────────────────────────────────────────────────────────────
@router.get("/staff")
@limiter.limit("30/minute")
async def staff_stream(request: Request, credentials: HTTPAuthorizationCredentials | None = Depends(_bearer)):
    from app.dependencies.auth import _authenticate_user
    from app.models.users import UserRole

    async with AsyncSessionLocal() as db:
        user = await _authenticate_user(credentials, db)
        wants = staff_filter(user.tenant_id, user.role == UserRole.super_admin)
    return _respond(request, wants, _token_end(credentials))


@router.get("/client")
@limiter.limit("30/minute")
async def client_stream(request: Request, credentials: HTTPAuthorizationCredentials | None = Depends(_bearer)):
    from app.dependencies.auth import _authenticate_client
    from app.models.bookings import Booking

    async with AsyncSessionLocal() as db:
        client = await _authenticate_client(credentials, db)
        rows = await db.execute(select(Booking.id).where(Booking.client_id == client.id, Booking.tenant_id == client.tenant_id))
        wants = client_filter(client.tenant_id, client.id, {r for (r,) in rows})
    return _respond(request, wants, _token_end(credentials))


@router.get("/partner")
@limiter.limit("30/minute")
async def partner_stream(request: Request, credentials: HTTPAuthorizationCredentials | None = Depends(_bearer)):
    from app.partners.dependencies import get_current_partner

    async with AsyncSessionLocal() as db:
        partner = await get_current_partner(credentials, db)
        wants = partner_filter(partner.tenant_id, partner.id)
    return _respond(request, wants, _token_end(credentials))


@router.get("/public/{doc}/{token}")
@limiter.limit("30/minute")
async def public_stream(request: Request, doc: str, token: str):
    async with AsyncSessionLocal() as db:
        if doc == "contract":
            from app.routers.contract.public import _load_contract_by_token
            row = await _load_contract_by_token(db, token)
            kind = "contracts"
        elif doc == "invoice":
            from app.routers.invoice.public import _load_invoice_by_token
            row = await _load_invoice_by_token(db, token)
            kind = "invoices"
        elif doc == "quotation":
            from app.routers.quotations import _public_quotation
            row = await _public_quotation(db, token)
            kind = "quotations"
        else:
            raise NotFoundError(title="Not Found", message="Unknown document type.")
        wants = document_filter(
            row.tenant_id, kind, row.id, getattr(row, "booking_id", None), getattr(row, "client_id", None)
        )
    return _respond(request, wants, time.time() + _MAX_STREAM_SECONDS)
