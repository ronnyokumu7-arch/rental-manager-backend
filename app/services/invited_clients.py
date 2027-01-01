# app/services/invited_clients.py
"""
Invited clients: "Invite client" makes a client row at once, with the first
name, last name and phone typed by the agency, marked is_invited. The person
fills in the rest through their link, which turns that same row into a normal
pending client (routers/client_invites.py::submit_invite).

While invited, a row can only be shared again (a new link, with the name and
phone corrected if needed) or deleted for good. Seven days after its link
expires, the daily job deletes it.

Also here: releasing a link's uploaded files, used by revoke, renew, delete
and the daily job.
"""
import logging
import secrets
from datetime import datetime, timedelta, timezone

from sqlalchemy import exists, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import BadRequestError, ConflictError
from app.models.client_invite import ClientInvite, ClientInviteStatus
from app.models.clients import Client, ClientStatus
from app.models.document_registry import DocumentRegistry
from app.models.quotations import Quotation
from app.schemas.client_invite import ClientInviteCreate
from app.services.client_identity import collect_client_identity_conflicts
from app.services.document_security import INVITE_OWNER_TYPE
from app.services.storage import delete_file

logger = logging.getLogger(__name__)

# An Invited row is deleted this long after its link expires.
KEEP_AFTER_EXPIRY = timedelta(days=7)


def full_name(first_name: str, last_name: str) -> str:
    return " ".join(part for part in [first_name.strip(), last_name.strip()] if part)


# ─── A link's uploaded files ────────────────────────────────────────────────

def invite_documents(invite: ClientInvite):
    """Registry rows owned by this invite, always inside its own agency."""
    return (
        DocumentRegistry.tenant_id == invite.tenant_id,
        DocumentRegistry.owner_type == INVITE_OWNER_TYPE,
        DocumentRegistry.owner_id == invite.id,
    )


async def adopt_legacy_invite_documents(db: AsyncSession, invite: ClientInvite) -> None:
    """
    Uploads made before invite documents had their own owner type were
    registered as ('client', invite.id), a number that can belong to a real
    client. Move exactly those rows (matched by this invite's own file URLs)
    over to the invite so they can never touch that client.
    """
    urls = [url for url in (invite.uploaded_files or {}).values() if url]
    if not urls:
        return
    await db.execute(
        update(DocumentRegistry)
        .where(
            DocumentRegistry.tenant_id == invite.tenant_id,
            DocumentRegistry.owner_type == "client",
            DocumentRegistry.owner_id == invite.id,
            DocumentRegistry.file_ref.in_(urls),
        )
        .values(owner_type=INVITE_OWNER_TYPE)
    )


async def release_invite_files(db: AsyncSession, invite: ClientInvite) -> None:
    """Delete a link's uploaded files and free its documents, so the person
    can send the same documents through another link. Doesn't commit."""
    for url in dict(invite.uploaded_files or {}).values():
        if not url:
            continue
        try:
            delete_file(url, tenant_id=invite.tenant_id)
        except Exception:
            pass
    await adopt_legacy_invite_documents(db, invite)
    await db.execute(
        update(DocumentRegistry)
        .where(*invite_documents(invite), DocumentRegistry.is_active.is_(True))
        .values(is_active=False)
    )
    invite.uploaded_files = None


# ─── Invited rows ───────────────────────────────────────────────────────────

async def _assert_phone_free(
    db: AsyncSession, tenant_id: int, phone: str, exclude_client_id: int | None = None
) -> None:
    conflicts = await collect_client_identity_conflicts(
        db, tenant_id, phone=phone, exclude_client_id=exclude_client_id,
    )
    if conflicts:
        raise ConflictError(
            title="Already on File",
            message=conflicts[0].message,
            details={"conflicts": [c.message for c in conflicts]},
        )


def _new_link(tenant_id: int, client: Client, ttl_days: int) -> ClientInvite:
    expires_at = datetime.now(timezone.utc) + timedelta(days=ttl_days)
    client.invite_expires_at = expires_at
    return ClientInvite(
        tenant_id=tenant_id,
        token=secrets.token_urlsafe(32),
        status=ClientInviteStatus.pending,
        expires_at=expires_at,
        expected_name=client.full_name,
        expected_phone=client.phone,
        client_id=client.id,
    )


async def create_invited_client(
    db: AsyncSession, tenant_id: int, payload: ClientInviteCreate
) -> ClientInvite:
    """Make the Invited row and its first link. Doesn't commit."""
    await _assert_phone_free(db, tenant_id, payload.phone)
    client = Client(
        tenant_id=tenant_id,
        first_name=payload.first_name,
        last_name=payload.last_name,
        full_name=full_name(payload.first_name, payload.last_name),
        phone=payload.phone,
        status=ClientStatus.pending,
        is_invited=True,
    )
    db.add(client)
    await db.flush()
    invite = _new_link(tenant_id, client, payload.ttl_days)
    db.add(invite)
    await db.flush()
    return invite


async def invited_row_for_quotation(
    db: AsyncSession, tenant_id: int, client_name: str, phone: str, expires_at: datetime
) -> Client | None:
    """When a quotation is accepted by someone not on file yet, they show on
    the Clients list as Invited (their quotation link fills the row in).
    None when the phone already belongs to someone: the link then works as
    before, without a row. Doesn't commit."""
    conflicts = await collect_client_identity_conflicts(db, tenant_id, phone=phone)
    if conflicts:
        return None
    parts = " ".join((client_name or "").split()).split(" ")
    first, last = parts[0], " ".join(parts[1:])
    client = Client(
        tenant_id=tenant_id,
        first_name=first or None,
        last_name=last or None,
        full_name=" ".join(parts).strip() or phone,
        phone=phone,
        status=ClientStatus.pending,
        is_invited=True,
        invite_expires_at=expires_at,
    )
    db.add(client)
    await db.flush()
    return client


def assert_invited(client: Client) -> None:
    if not client.is_invited:
        raise BadRequestError(
            title="Already Onboarded",
            message="This client has already filled in their details.",
        )


async def open_links(db: AsyncSession, client: Client) -> list[ClientInvite]:
    return (await db.execute(
        select(ClientInvite).where(
            ClientInvite.client_id == client.id,
            ClientInvite.tenant_id == client.tenant_id,
            ClientInvite.status == ClientInviteStatus.pending,
        ).order_by(ClientInvite.created_at.desc())
    )).scalars().all()


async def renew_invite(
    db: AsyncSession, client: Client, payload: ClientInviteCreate
) -> ClientInvite:
    """A new link for an Invited row, with its name and phone as typed now.
    The old link stops working. Doesn't commit."""
    assert_invited(client)
    await _assert_phone_free(db, client.tenant_id, payload.phone, exclude_client_id=client.id)
    for old in await open_links(db, client):
        await release_invite_files(db, old)
        old.status = ClientInviteStatus.revoked
    client.first_name = payload.first_name
    client.last_name = payload.last_name
    client.full_name = full_name(payload.first_name, payload.last_name)
    client.phone = payload.phone
    invite = _new_link(client.tenant_id, client, payload.ttl_days)
    db.add(invite)
    await db.flush()
    return invite


async def delete_invited_client(db: AsyncSession, client: Client) -> None:
    """Delete an Invited row for good, with its links and their files.
    Doesn't commit."""
    assert_invited(client)
    links = (await db.execute(
        select(ClientInvite).where(
            ClientInvite.client_id == client.id,
            ClientInvite.tenant_id == client.tenant_id,
        )
    )).scalars().all()
    for link in links:
        await release_invite_files(db, link)
        await db.delete(link)
    await db.delete(client)


async def purge_invites(db: AsyncSession, now: datetime | None = None) -> tuple[int, int]:
    """
    Daily clean-up, all agencies (the caller sets the system RLS context):
    - Invited rows whose link expired 7+ days ago are deleted.
    - Open or revoked links from before invites became rows (no row, not a
      quotation's link) are deleted: the Invites tab that listed them is gone.
    Returns (rows deleted, old links deleted). Commits.
    """
    now = now or datetime.now(timezone.utc)
    stale = (await db.execute(
        select(Client).where(
            Client.is_invited.is_(True),
            Client.invite_expires_at.is_not(None),
            Client.invite_expires_at <= now - KEEP_AFTER_EXPIRY,
        )
    )).scalars().all()
    for client in stale:
        await delete_invited_client(db, client)

    old_links = (await db.execute(
        select(ClientInvite).where(
            ClientInvite.client_id.is_(None),
            ClientInvite.status != ClientInviteStatus.accepted,
            ~exists().where(
                Quotation.share_token == ClientInvite.token,
                Quotation.tenant_id == ClientInvite.tenant_id,
            ),
        )
    )).scalars().all()
    for link in old_links:
        await release_invite_files(db, link)
        await db.delete(link)

    await db.commit()
    return len(stale), len(old_links)
