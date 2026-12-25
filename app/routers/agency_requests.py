# app/routers/agency_requests.py
"""
Demo requests from the landing site, and their review by super-admins.

POST /agency-requests (public, the form on rentalgarage.co.ke/request-demo)
    Always answers the same "received" reply, so a bot can't tell whether it
    got through. Spam is dropped quietly: a filled-in trap field, a form sent
    within 3 seconds of opening, the same email again within a day, or more
    than 3 requests a day from one visitor. Each visitor may also only try 5
    times an hour. A real request is stored, the super-admins get an email and
    the requester gets a "we've received it" email.

GET /agency-requests, GET and PATCH /agency-requests/{id} (super-admins only)
    The review list. Approving means a super-admin created the agency from the
    request (its id is kept). Rejecting keeps a private note and sends nothing.
"""
import hashlib
import hmac
import logging
from datetime import datetime, timedelta, timezone
from typing import Literal, Optional

from fastapi import APIRouter, BackgroundTasks, Depends, Query, Request
from pydantic import BaseModel, EmailStr, Field, field_validator
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.errors import BadRequestError, NotFoundError
from app.core.limiter import client_ip, limiter
from app.core.phone import normalize_phone
from app.db.database import get_db, set_system_rls_context
from app.dependencies.rbac import require_role
from app.models.agency_requests import APPROVED, NEW, STATUSES, AgencyRequest
from app.models.tenants import Tenant
from app.models.users import User, UserRole
from app.services._email.agency_requests import (
    send_agency_request_received,
    send_agency_request_to_admins,
)

logger = logging.getLogger(__name__)
settings = get_settings()

router = APIRouter(prefix="/agency-requests", tags=["Agency requests"])
super_admin_only = Depends(require_role([UserRole.super_admin]))

#: A person needs at least this long to fill in the form; bots are faster.
MIN_FILL_MS = 3000
#: Requests kept per visitor per day (more are dropped quietly).
MAX_PER_VISITOR_PER_DAY = 3

FleetSize = Literal["1-5", "6-15", "16-40", "41+"]
Status = Literal["new", "approved", "rejected"]


# ─── Schemas ─────────────────────────────────────────────────────────────────

def _clean(value: Optional[str]) -> Optional[str]:
    if value is None:
        return None
    text = " ".join(value.split()) if "\n" not in value else value.strip()
    return text or None


class AgencyRequestIn(BaseModel):
    agency_name: str = Field(min_length=2, max_length=200)
    contact_name: str = Field(min_length=2, max_length=150)
    email: EmailStr = Field(max_length=255)
    phone: str = Field(min_length=7, max_length=30)
    fleet_size: FleetSize
    town: str = Field(min_length=2, max_length=100)
    message: Optional[str] = Field(default=None, max_length=2000)
    #: Trap field: hidden from people, filled in by bots. Must stay empty.
    website: Optional[str] = Field(default=None, max_length=500)
    #: How long the form was open before sending (milliseconds), from the page.
    elapsed_ms: int = Field(default=0, ge=0)

    @field_validator("agency_name", "contact_name", "town", "message", mode="before")
    @classmethod
    def _strip(cls, v):
        return _clean(v) if isinstance(v, str) else v

    @field_validator("phone")
    @classmethod
    def _phone(cls, v: str) -> str:
        phone = normalize_phone(v) or ""
        if sum(ch.isdigit() for ch in phone) < 9:
            raise ValueError("Enter a valid phone number")
        return phone

    @field_validator("email")
    @classmethod
    def _email(cls, v: str) -> str:
        return v.strip().lower()


class AgencyRequestReceived(BaseModel):
    received: bool = True
    message: str = "Thanks! We've received your request and will be in touch shortly."


class AgencyRequestOut(BaseModel):
    id: int
    agency_name: str
    contact_name: str
    email: str
    phone: str
    fleet_size: str
    town: str
    message: Optional[str]
    status: str
    review_note: Optional[str]
    reviewed_by: Optional[int]
    reviewed_at: Optional[datetime]
    tenant_id: Optional[int]
    created_at: datetime

    model_config = {"from_attributes": True}


class AgencyRequestList(BaseModel):
    items: list[AgencyRequestOut]
    total: int
    page: int
    page_size: int
    counts: dict[str, int]


class AgencyRequestUpdate(BaseModel):
    status: Status
    review_note: Optional[str] = Field(default=None, max_length=2000)
    #: The agency created from this request (approving).
    tenant_id: Optional[int] = Field(default=None, ge=1)


# ─── Public form ─────────────────────────────────────────────────────────────

def _visitor_hash(request: Request) -> str:
    """A keyed hash of the visitor's address: counts repeats without keeping the address."""
    return hmac.new(
        settings.SECRET_KEY.encode(), f"agency-request:{client_ip(request)}".encode(), hashlib.sha256
    ).hexdigest()


async def _admin_emails(db: AsyncSession) -> list[str]:
    rows = await db.scalars(
        select(User.email).where(
            User.role == UserRole.super_admin,
            User.is_active.is_(True),
            User.is_suspended.is_(False),
        )
    )
    return sorted({email.strip().lower() for email in rows if email and email.strip()})


@router.post("", response_model=AgencyRequestReceived, status_code=202)
@limiter.limit("5/hour")
async def submit_agency_request(
    request: Request,
    payload: AgencyRequestIn,
    background: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
):
    reply = AgencyRequestReceived()

    if payload.website or payload.elapsed_ms < MIN_FILL_MS:
        logger.info("agency_request_dropped reason=%s", "trap" if payload.website else "too_fast")
        return reply

    await set_system_rls_context(db)
    now = datetime.now(timezone.utc)
    day_ago = now - timedelta(days=1)
    visitor = _visitor_hash(request)

    same_email = await db.scalar(
        select(func.count()).select_from(AgencyRequest).where(
            AgencyRequest.email == payload.email, AgencyRequest.created_at >= day_ago
        )
    )
    same_visitor = await db.scalar(
        select(func.count()).select_from(AgencyRequest).where(
            AgencyRequest.ip_hash == visitor, AgencyRequest.created_at >= day_ago
        )
    )
    if same_email or (same_visitor or 0) >= MAX_PER_VISITOR_PER_DAY:
        logger.info("agency_request_dropped reason=%s", "repeat_email" if same_email else "visitor_limit")
        return reply

    row = AgencyRequest(
        agency_name=payload.agency_name,
        contact_name=payload.contact_name,
        email=payload.email,
        phone=payload.phone,
        fleet_size=payload.fleet_size,
        town=payload.town,
        message=payload.message,
        status=NEW,
        ip_hash=visitor,
    )
    db.add(row)
    admins = await _admin_emails(db)
    await db.commit()
    logger.info("agency_request_received id=%s admins=%s", row.id, len(admins))

    if admins:
        background.add_task(
            send_agency_request_to_admins,
            admins,
            agency_name=payload.agency_name,
            contact_name=payload.contact_name,
            email=payload.email,
            phone=payload.phone,
            fleet_size=payload.fleet_size,
            town=payload.town,
            message=payload.message,
        )
    background.add_task(
        send_agency_request_received,
        payload.email,
        contact_name=payload.contact_name,
        agency_name=payload.agency_name,
    )
    return reply


# ─── Super-admin review ──────────────────────────────────────────────────────

@router.get("", response_model=AgencyRequestList)
async def list_agency_requests(
    status: Optional[Status] = Query(default=None),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=50, ge=1, le=200),
    db: AsyncSession = Depends(get_db),
    current_user: User = super_admin_only,
):
    query = select(AgencyRequest)
    total_query = select(func.count()).select_from(AgencyRequest)
    if status:
        query = query.where(AgencyRequest.status == status)
        total_query = total_query.where(AgencyRequest.status == status)
    rows = await db.scalars(
        query.order_by(AgencyRequest.created_at.desc(), AgencyRequest.id.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
    )
    total = await db.scalar(total_query) or 0
    counted = await db.execute(
        select(AgencyRequest.status, func.count()).group_by(AgencyRequest.status)
    )
    counts = {name: 0 for name in STATUSES}
    counts.update({name: n for name, n in counted.all()})
    return AgencyRequestList(
        items=[AgencyRequestOut.model_validate(r) for r in rows],
        total=total,
        page=page,
        page_size=page_size,
        counts=counts,
    )


@router.get("/{request_id}", response_model=AgencyRequestOut)
async def get_agency_request(
    request_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = super_admin_only,
):
    """One request: fills in the Create agency form."""
    row = await db.get(AgencyRequest, request_id)
    if row is None:
        raise NotFoundError(title="Request not found", message="This agency request doesn't exist.")
    return row


@router.patch("/{request_id}", response_model=AgencyRequestOut)
async def review_agency_request(
    request_id: int,
    payload: AgencyRequestUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = super_admin_only,
):
    row = await db.get(AgencyRequest, request_id)
    if row is None:
        raise NotFoundError(title="Request not found", message="This agency request doesn't exist.")

    if payload.tenant_id is not None:
        if payload.status != APPROVED:
            raise BadRequestError(message="Only an approved request can be linked to an agency.")
        if await db.get(Tenant, payload.tenant_id) is None:
            raise BadRequestError(message="That agency doesn't exist.")
        row.tenant_id = payload.tenant_id
    elif payload.status != APPROVED:
        row.tenant_id = None

    row.status = payload.status
    if payload.review_note is not None:
        row.review_note = payload.review_note.strip() or None
    if payload.status == NEW:
        row.reviewed_by = None
        row.reviewed_at = None
    else:
        row.reviewed_by = current_user.id
        row.reviewed_at = datetime.now(timezone.utc)

    await db.commit()
    await db.refresh(row)
    logger.info("agency_request_reviewed id=%s status=%s by=%s", row.id, row.status, current_user.id)
    return row
