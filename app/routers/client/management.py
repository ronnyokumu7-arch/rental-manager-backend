"""
✅ CLIENT CRUD — identity engine + risk flags + tenant-scoped caching.
✅ PORTAL AUTH: Password hashing for client portal users.
✅ DRIVER LINKING: Endpoints to link/unlink unified drivers to clients.
✅ PORTAL INVITE: Generate secure setup links for existing clients.

✅ ERROR SYSTEM: typed AppException subclasses (app.core.errors).
"""
import logging
import secrets
from datetime import datetime, timedelta, timezone
from typing import Literal

from fastapi import APIRouter, BackgroundTasks, Depends, Query, Request, status
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.brand import app_url
from app.core.config import get_settings
from app.core.errors import BadRequestError, ConflictError, NotFoundError
from app.db.database import get_db
from app.core.limiter import limiter
from app.core.security import get_password_hash, verify_password
from app.dependencies.auth import get_current_user, get_current_client
from app.dependencies.subscription import require_active_subscription
from app.dependencies.commission_lock import require_not_commission_locked
from app.dependencies.tenant import TenantScope, get_tenant_scope, require_mutation_tenant_scope
from app.models.users import User
from app.models.clients import Client
from app.models.drivers import Driver, DriverEmploymentType
from app.models.bookings import Booking, BookingStatus
from app.schemas.client import ClientCreate, ClientOut, ClientUpdate, ClientDriverBlock
from app.schemas.pagination import PaginatedResponse, paginate_items, paginate_cached_items
from app.services.invited_clients import delete_invited_client
from app.services.cache import get_cached_client_list, set_cached_client_list, invalidate_client_cache
from app.services.client_identity import (
    collect_client_identity_conflicts,
    compute_risk_flags,
)
from app.services.client_tasks import ClientTaskService
from app.services.storage import delete_file
from app.services.notification_triggers import NotificationTriggers
from app.routers.client_auth import issue_client_token, pass_was_remembered
from app.services._email.agency import agency_for_email
from app.services._email.client_portal import send_client_portal_invite
from ._helpers import get_authorized_client_async

settings = get_settings()
router = APIRouter()
logger = logging.getLogger(__name__)

ACTIVE_BLOCKING_STATUSES = [
    BookingStatus.pending,
    BookingStatus.confirmed,
    BookingStatus.active,
]


# ─── Schemas ─────────────────────────────────────────────────────────────────

class ClientPasswordUpdate(BaseModel):
    """Schema for client self-service password change."""
    current_password: str
    new_password: str = Field(..., min_length=8, max_length=128)


class PortalInviteRequest(BaseModel):
    """Schema for staff to invite a client to the portal (always emailed; the link can also be copied)."""
    client_id: int
    channel: Literal["sms", "email"] = "email"


# ─── Helpers ─────────────────────────────────────────────────────────────────

def _conflict_error(conflicts, title: str = "Duplicate Client Details") -> ConflictError:
    messages = [c.message for c in conflicts]
    return ConflictError(
        title=title,
        message=messages[0] if messages else "A person with these details already exists.",
        details={"conflicts": messages},
    )


def _concat_full_name(first_name: str, last_name: str) -> str:
    return " ".join(part for part in [first_name.strip(), last_name.strip()] if part)


def _client_driver_fields(block: ClientDriverBlock) -> dict:
    return {
        "driver_full_name": block.full_name,
        "driver_phone": block.phone,
        "driver_id_number": block.id_number,
        "driver_dl_number": block.dl_number,
        "driver_dl_expiry": block.dl_expiry,
        "driver_dl_issued_date": block.dl_issued_date,
    }


def _safe_delete_orphan(url: str | None, tenant_id: int) -> None:
    if not url:
        return
    try:
        delete_file(url, tenant_id=tenant_id)
    except Exception as e:
        print(f"⚠️ Warning: failed to delete orphaned file {url}: {e}")


async def _assert_no_live_bookings(db: AsyncSession, client_id: int, action: str) -> None:
    live_booking = (await db.execute(
        select(Booking).where(
            Booking.client_id == client_id,
            Booking.status.in_(ACTIVE_BLOCKING_STATUSES),
        )
    )).scalars().first()
    if live_booking:
        raise BadRequestError(
            title="Client Has Active Bookings",
            message=f"This client has active bookings. Complete or cancel them before {action} this client.",
        )


# ---------------------------------------------------------------------------
# CREATE
# ---------------------------------------------------------------------------

@router.post("/", response_model=ClientOut, status_code=status.HTTP_201_CREATED)
@limiter.limit("100/minute")
async def create_client(
    request: Request,
    client: ClientCreate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_not_commission_locked),
    scope: TenantScope = Depends(require_mutation_tenant_scope),
):
    conflicts = await collect_client_identity_conflicts(
        db, scope.tenant_id,
        phone=client.phone, email=client.email,
        id_type=client.id_type, id_number=client.id_number,
        dl_number=client.dl_number,
    )
    if conflicts:
        raise _conflict_error(conflicts)

    is_flagged, flag_notes = await compute_risk_flags(
        db, scope.tenant_id,
        own_phone=client.phone, next_of_kin_phone=client.next_of_kin_phone,
    )

    client_data = client.model_dump(exclude={"driver", "password"})
    client_data["full_name"] = _concat_full_name(client.first_name, client.last_name)

    if client.is_portal_user and client.password:
        # ✅ FIXED: Use get_password_hash instead of hash_password
        client_data["password_hash"] = get_password_hash(client.password)
    else:
        client_data["is_portal_user"] = False

    db_client = Client(
        **client_data, tenant_id=scope.tenant_id,
        is_flagged=is_flagged, flag_notes=flag_notes,
    )

    if client.driving_arrangement == "own_driver" and client.driver:
        for field, value in _client_driver_fields(client.driver).items():
            setattr(db_client, field, value)

    db.add(db_client)
    await db.flush()

    try:
        await NotificationTriggers.on_client_created(
            db=db, tenant_id=db_client.tenant_id,
            target_user_id=current_user.id,
            client_name=db_client.full_name, client_id=db_client.id,
        )
    except Exception as e:
        logger.exception("Failed to trigger client creation notification")
    # The activity feed's "New Client Added" belongs here, when a client is added
    # (it used to be logged on every new booking instead, 2027-01-01).
    try:
        from app.services.activity_logs.client import ClientActivityLogger

        await ClientActivityLogger.on_created(
            db=db, tenant_id=db_client.tenant_id, user_id=current_user.id, client=db_client,
        )
    except Exception:
        logger.exception("Failed to log client creation")

    try:
        await db.commit()
        await db.refresh(db_client)
    except IntegrityError:
        await db.rollback()
        raise ConflictError(
            title="Client Already Exists",
            message="A client with these details already exists.",
        )

    await ClientTaskService.on_client_created(db, db_client, db_client.tenant_id)
    await invalidate_client_cache(db_client.tenant_id)

    return db_client


# ---------------------------------------------------------------------------
# READ & SELF-SERVICE
# ---------------------------------------------------------------------------

@router.get("/me", response_model=ClientOut)
@limiter.limit("60/minute")
async def get_current_client_profile(
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_client: Client = Depends(get_current_client),
):
    """Returns the full profile of the currently authenticated client."""
    return current_client


@router.patch("/me/password", status_code=status.HTTP_200_OK)
@limiter.limit("10/minute")
async def change_client_password(
    request: Request,
    payload: ClientPasswordUpdate,
    db: AsyncSession = Depends(get_db),
    current_client: Client = Depends(get_current_client),
):
    """Allows a logged-in client to change their own password."""
    if not current_client.password_hash or not verify_password(payload.current_password, current_client.password_hash):
        raise BadRequestError(
            title="Invalid Current Password",
            message="The current password you entered is incorrect.",
        )

    # ✅ FIXED: Use get_password_hash instead of hash_password
    current_client.password_hash = get_password_hash(payload.new_password)
    # Every other device is signed out; this one carries on with a fresh pass.
    current_client.sessions_valid_from = datetime.now(timezone.utc)
    access_token = issue_client_token(current_client, pass_was_remembered(request))
    await db.commit()

    return {
        "type": "success",
        "title": "Password Updated",
        "message": "Your password has been changed. Any other device you were signed in on has been signed out.",
        "access_token": access_token,
    }


# ✅ Portal Invite Endpoint
@router.post("/invite-portal", status_code=status.HTTP_200_OK)
@limiter.limit("20/minute")
async def invite_client_to_portal(
    request: Request,
    payload: PortalInviteRequest,
    background: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_active_subscription),
):
    """
    Email the client a setup link (valid 48 hours) to choose their portal password.
    Clients sign in with email only, so an email address is required first.
    """
    client = await get_authorized_client_async(payload.client_id, current_user, db)

    if client.is_portal_user:
        raise BadRequestError(
            title="Already Invited",
            message="This client has already been invited to the portal.",
        )
    email = (client.email or "").strip()
    if not email:
        raise BadRequestError(
            title="Email Needed",
            message="Add the client's email address first. They sign in to the portal with it.",
        )

    # Generate a secure setup token (valid for 48 hours)
    setup_token = secrets.token_urlsafe(32)
    client.verification_token = setup_token
    client.verification_expires_at = datetime.now(timezone.utc) + timedelta(hours=48)
    await db.commit()

    # Build the setup URL
    # (Was getattr(settings, "FRONTEND_URL", ...): no such setting, so live links pointed at localhost.)
    setup_url = f"{app_url()}/client/setup?token={setup_token}&client_id={client.id}&tenant_id={client.tenant_id}"

    agency = await agency_for_email(db, client.tenant_id)
    background.add_task(send_client_portal_invite, email, client.full_name or "there", agency, setup_url, 48)

    return {
        "type": "success",
        "title": "Invite Sent",
        "message": f"We emailed {client.full_name} a setup link at {email}. It expires in 48 hours.",
        "setup_url": setup_url,
        "channel": "email",
    }


@router.get("/", response_model=PaginatedResponse[ClientOut])
@limiter.limit("60/minute")
async def list_clients(
    request: Request,
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_active_subscription),
    scope: TenantScope = Depends(get_tenant_scope),
    include_invited: bool = Query(False, description="Also list Invited clients (the Clients page)"),
):
    # Invited clients (link sent, not filled in) only show on the Clients
    # page; every other list (bookings, search, dashboard) leaves them out.
    cached = await get_cached_client_list(scope.tenant_id, archived=False, invited=include_invited)
    if cached is not None:
        return paginate_cached_items(cached, page=page, page_size=page_size)

    stmt = select(Client).where(Client.is_archived == False)
    if not include_invited:
        stmt = stmt.where(Client.is_invited.is_(False))
    if scope.tenant_id is not None:
        stmt = stmt.where(Client.tenant_id == scope.tenant_id)
    stmt = stmt.order_by(Client.created_at.desc())

    result = await db.execute(stmt)
    clients = result.scalars().all()
    await set_cached_client_list(scope.tenant_id, archived=False, clients=clients, invited=include_invited)

    return paginate_items(clients, total=len(clients), page=page, page_size=page_size)


@router.get("/archived", response_model=PaginatedResponse[ClientOut])
@limiter.limit("60/minute")
async def list_archived_clients(
    request: Request,
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_active_subscription),
    scope: TenantScope = Depends(get_tenant_scope),
):
    cached = await get_cached_client_list(scope.tenant_id, archived=True)
    if cached is not None:
        return paginate_cached_items(cached, page=page, page_size=page_size)

    stmt = select(Client).where(Client.is_archived == True)
    if scope.tenant_id is not None:
        stmt = stmt.where(Client.tenant_id == scope.tenant_id)
    stmt = stmt.order_by(Client.archived_at.desc())

    result = await db.execute(stmt)
    clients = result.scalars().all()
    await set_cached_client_list(scope.tenant_id, archived=True, clients=clients)

    return paginate_items(clients, total=len(clients), page=page, page_size=page_size)


@router.get("/{client_id}", response_model=ClientOut)
@limiter.limit("60/minute")
async def get_client(
    request: Request, client_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_active_subscription),
):
    return await get_authorized_client_async(client_id, current_user, db)


# ---------------------------------------------------------------------------
# UPDATE
# ---------------------------------------------------------------------------

@router.patch("/{client_id}", response_model=ClientOut)
@limiter.limit("30/minute")
async def update_client(
    request: Request, client_id: int, updates: ClientUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_active_subscription),
):
    client = await get_authorized_client_async(client_id, current_user, db)
    update_data = updates.model_dump(exclude_unset=True, exclude={"driver", "password"})

    raw_update = updates.model_dump(exclude_unset=True)
    if "password" in raw_update:
        if updates.password:
            # ✅ FIXED: Use get_password_hash instead of hash_password
            update_data["password_hash"] = get_password_hash(updates.password)
            update_data["is_portal_user"] = True
        else:
            update_data["password_hash"] = None
            update_data["is_portal_user"] = False

    if {"first_name", "last_name"} & update_data.keys():
        merged_first = update_data.get("first_name", client.first_name) or ""
        merged_last = update_data.get("last_name", client.last_name) or ""
        concatenated = _concat_full_name(merged_first, merged_last)
        if concatenated:
            update_data["full_name"] = concatenated
        update_data.pop("full_name", None) if not concatenated else None

    final_phone = update_data.get("phone", client.phone)
    final_email = update_data.get("email", client.email)
    final_id_type = update_data.get("id_type", client.id_type)
    final_id_number = update_data.get("id_number", client.id_number)
    final_dl_number = update_data.get("dl_number", client.dl_number)
    final_next_of_kin_phone = update_data.get("next_of_kin_phone", client.next_of_kin_phone)

    identity_keys = {"phone", "email", "id_type", "id_number", "dl_number"}
    if identity_keys & update_data.keys():
        conflicts = await collect_client_identity_conflicts(
            db, client.tenant_id,
            phone=final_phone, email=final_email,
            id_type=final_id_type, id_number=final_id_number,
            dl_number=final_dl_number, exclude_client_id=client.id,
        )
        if conflicts:
            raise _conflict_error(conflicts)

    next_arrangement = update_data.get("driving_arrangement", client.driving_arrangement)
    if updates.driver is not None and next_arrangement == "own_driver":
        old_driver_id = client.driver_id_number
        old_driver_dl = client.driver_dl_number

        for field, value in _client_driver_fields(updates.driver).items():
            setattr(client, field, value)

        driver_identity_changed = (
            updates.driver.id_number != old_driver_id or
            updates.driver.dl_number != old_driver_dl
        )
        if driver_identity_changed:
            for slot in ("driver_id_image_front", "driver_dl_image_front"):
                old_url = getattr(client, slot)
                setattr(client, slot, None)
                _safe_delete_orphan(old_url, client.tenant_id)

    if "driving_arrangement" in update_data and update_data["driving_arrangement"] != "own_driver":
        # model_construct: only the field names are needed, so nothing is checked.
        for field in _client_driver_fields(ClientDriverBlock.model_construct(
            full_name="x", phone="x", id_number="x", dl_number="x"
        )).keys():
            setattr(client, field, None)
        for slot in ("driver_id_image_front", "driver_dl_image_front"):
            old_url = getattr(client, slot)
            setattr(client, slot, None)
            _safe_delete_orphan(old_url, client.tenant_id)

    for field, value in update_data.items():
        setattr(client, field, value)

    if {"phone", "next_of_kin_phone"} & update_data.keys():
        is_flagged, flag_notes = await compute_risk_flags(
            db, client.tenant_id,
            own_phone=final_phone, next_of_kin_phone=final_next_of_kin_phone,
            exclude_client_id=client.id,
        )
        client.is_flagged = is_flagged
        client.flag_notes = flag_notes

    try:
        await db.commit()
        await db.refresh(client)
    except IntegrityError:
        await db.rollback()
        raise ConflictError(title="Client Already Exists", message="A client with these details already exists.")

    await invalidate_client_cache(client.tenant_id)
    return client


# ---------------------------------------------------------------------------
# DRIVER LINKING (Unified Model)
# ---------------------------------------------------------------------------

@router.post("/{client_id}/link-driver", response_model=ClientOut)
@limiter.limit("20/minute")
async def link_driver_to_client(
    request: Request, client_id: int,
    payload: dict,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_active_subscription),
):
    client = await get_authorized_client_async(client_id, current_user, db)
    
    driver_id = payload.get("driver_id")
    if not driver_id:
        raise BadRequestError(title="Missing driver_id", message="driver_id is required in payload")

    driver = (await db.execute(
        select(Driver).where(Driver.id == driver_id, Driver.tenant_id == client.tenant_id)
    )).scalars().first()

    if not driver:
        raise NotFoundError(title="Driver Not Found", message="Driver not found in your tenant")

    driver.client_id = client.id
    driver.employment_type = DriverEmploymentType.client.value
    client.driving_arrangement = "own_driver"

    await db.commit()
    await db.refresh(client)
    await invalidate_client_cache(client.tenant_id)
    
    return client


@router.post("/{client_id}/unlink-driver", response_model=ClientOut)
@limiter.limit("20/minute")
async def unlink_driver_from_client(
    request: Request, client_id: int,
    payload: dict,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_active_subscription),
):
    client = await get_authorized_client_async(client_id, current_user, db)
    
    driver_id = payload.get("driver_id")
    if not driver_id:
        raise BadRequestError(title="Missing driver_id", message="driver_id is required in payload")

    driver = (await db.execute(
        select(Driver).where(
            Driver.id == driver_id, 
            Driver.tenant_id == client.tenant_id,
            Driver.client_id == client.id
        )
    )).scalars().first()

    if not driver:
        raise NotFoundError(title="Driver Not Linked", message="This driver is not linked to this client")

    driver.client_id = None
    driver.employment_type = DriverEmploymentType.contracted.value

    await db.commit()
    await db.refresh(client)
    await invalidate_client_cache(client.tenant_id)
    
    return client


# ---------------------------------------------------------------------------
# ARCHIVE / RESTORE / DELETE
# ---------------------------------------------------------------------------

@router.post("/{client_id}/archive", response_model=ClientOut)
@limiter.limit("10/minute")
async def archive_client(
    request: Request, client_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_active_subscription),
):
    client = await get_authorized_client_async(client_id, current_user, db)
    if client.is_invited:
        raise BadRequestError(title="Still Invited", message="This client hasn't filled in their link yet. Delete them instead.")
    if client.is_archived:
        raise BadRequestError(title="Already Archived", message="This client is already archived.")

    await _assert_no_live_bookings(db, client.id, "archiving")

    client.is_archived = True
    client.archived_at = datetime.now(timezone.utc)
    await db.commit()
    await db.refresh(client)
    await invalidate_client_cache(client.tenant_id)
    return client


@router.post("/{client_id}/restore", response_model=ClientOut)
@limiter.limit("10/minute")
async def restore_client(
    request: Request, client_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_active_subscription),
):
    client = await get_authorized_client_async(client_id, current_user, db)
    if not client.is_archived:
        raise BadRequestError(title="Nothing to Restore", message="This client is not archived.")

    client.is_archived = False
    client.archived_at = None
    await db.commit()
    await db.refresh(client)
    await invalidate_client_cache(client.tenant_id)
    return client


@router.delete("/{client_id}", status_code=status.HTTP_204_NO_CONTENT)
@limiter.limit("10/minute")
async def delete_client(
    request: Request, client_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_active_subscription),
):
    client = await get_authorized_client_async(client_id, current_user, db)
    if client.is_invited:
        # Never filled in their link: no bookings or documents, delete for good.
        tenant_id = client.tenant_id
        await delete_invited_client(db, client)
        await db.commit()
        await invalidate_client_cache(tenant_id)
        return None
    if not client.is_archived:
        raise BadRequestError(title="Archive First", message="Archive this client before deleting them.")

    await _assert_no_live_bookings(db, client.id, "deleting")

    try:
        await db.delete(client)
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise BadRequestError(title="Client Has History", message="This client has past bookings and cannot be deleted.")

    await invalidate_client_cache(client.tenant_id)
