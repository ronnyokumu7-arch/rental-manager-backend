# app/routers/client/client_invites.py
"""
✅ CLIENT INVITES — single-use onboarding links (tenant + public sides).

✅ ERROR SYSTEM: typed AppException subclasses (app.core.errors).
✅ UPGRADE:
  - Name split: first_name/last_name required; full_name computed server-side.
  - Driving arrangement: self_drive requires the client's DL; own_driver
    means the client rents for their personal driver and requires that
    driver's details and ID/DL images; chauffeur means the agency supplies
    a driver.
  - Document security: sha256 hash + forensic watermark + registry guard
    blocks duplicate documents across people.
  - Cross-entity identity checks prevent same person as client + driver.
  - PDFs accepted for doc slots; avatar image-only.

✅ INVITE ↔ MANAGEMENT PARITY (this pass):
  - own_driver no longer creates a linked Driver row.
  - The driver block + driver doc URLs are written onto the client's
    inline driver_* columns exactly as management.py::create_client does.
  - VALID_UPLOAD_FIELDS extended with driver_id_front / driver_dl_front.
  - After acceptance, invite-created clients are indistinguishable from
    manually-created ones, and the KYC gate passes cleanly.
"""

from fastapi import APIRouter, Depends, File, Query, Request, UploadFile, status
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.schemas.standard_response import success, success_with_data
from app.core.errors import (
    AppException,
    BadRequestError,
    ConflictError,
    GoneError,
    NotFoundError,
    ServerError,
    ValidationFailedError,
    navigate_action,
)
from app.core.limiter import limiter
from app.db.database import get_db, set_public_rls_context, set_rls_context
from app.dependencies.auth import get_current_user
from app.dependencies.subscription import require_active_subscription
from app.models.client_invite import ClientInvite, ClientInviteStatus
from app.models.quotations import Quotation, QuotationStatus
from app.models.clients import Client, ClientStatus
from app.models.tenants import Tenant
from app.models.users import User
from app.models.document_registry import DocumentRegistry
from app.schemas.client import ClientOut
from app.schemas.client_invite import (
    ClientIntakeCreate,
    ClientInviteCreate,
    ClientInviteOut,
    PublicInvitePreviewOut,
)
from app.services.client_identity import (
    collect_client_identity_conflicts,
    compute_risk_flags,
)
from app.services.document_security import (
    INVITE_OWNER_TYPE,
    assert_allowed_content_type,
    assert_no_cross_owner_duplicate,
    ingest_document,
)
from app.services.storage import delete_file
from app.services.invited_clients import (
    adopt_legacy_invite_documents as _adopt_legacy_invite_documents,
    assert_invited,
    create_invited_client,
    invite_documents as _invite_documents,
    open_links,
    release_invite_files,
    renew_invite,
)
from app.routers.client._helpers import get_authorized_client_async
from app.services.cache import invalidate_client_cache

router = APIRouter()

# ✅ Public-side errors send people to the marketing home, not the dashboard
_PUBLIC_HOME = navigate_action("Go Home", "/")

# ✅ Upload slots — client docs + client-owned driver docs.
#    Driver slots are only meaningful when arrangement == own_driver;
#    the upload handler rejects them if the invite can't know that yet.
#    (Arrangement is declared on the submit payload, not the upload call,
#    so we accept driver slots unconditionally here and let submit_invite
#    decide whether they're consumed.)
VALID_UPLOAD_FIELDS = {
    "avatar",
    "id_front",
    "dl_front",
    "driver_id_front",
    "driver_dl_front",
}

# Slots that may receive a PDF (everything except avatar).
_PDF_ALLOWED_FIELDS = {
    "id_front",
    "dl_front",
    "driver_id_front",
    "driver_dl_front",
}


# ---------------------------------------------------------------------------
# ✅ SHARED GUARDS
# ---------------------------------------------------------------------------

def _assert_upload_content_type(file: UploadFile, *, allow_pdf: bool) -> None:
    """Content-type guard: docs allow images+PDF; avatar images only."""
    assert_allowed_content_type(file.content_type, allow_pdf=allow_pdf)


def _conflict_error(conflicts, title: str = "Duplicate Client Details") -> ConflictError:
    messages = [c.message for c in conflicts]
    return ConflictError(
        title=title,
        message=messages[0] if messages else "A person with these details already exists.",
        details={"conflicts": messages},
    )


def _invite_live_or_raise(invite) -> None:
    """✅ Shared 404/410 guards for every token-scoped endpoint."""
    if not invite:
        raise NotFoundError(
            title="Invite Not Found",
            message="We couldn't find this invite. Check the link and try again.",
            action=_PUBLIC_HOME,
        )
    if invite.status != ClientInviteStatus.pending:
        raise GoneError(
            title="Invite Already Used or Revoked",
            message="This invite has already been used or was revoked. Ask the agency for a new link.",
            action=_PUBLIC_HOME,
        )
    if invite.is_expired:
        raise GoneError(
            title="Invite Expired",
            message="This invite has expired. Ask the agency for a new link.",
            action=_PUBLIC_HOME,
        )


def _concat_full_name(first_name: str, last_name: str) -> str:
    return " ".join(part for part in [first_name.strip(), last_name.strip()] if part)


# ─── TENANT SIDE ────────────────────────────────────────────────────────────

@router.post("/clients/invites", response_model=ClientInviteOut, status_code=status.HTTP_201_CREATED)
@limiter.limit("20/minute")
async def create_invite(
    request: Request,
    payload: ClientInviteCreate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_active_subscription),
):
    """✅ Invite a client: makes an "Invited" client row (first name, last
    name, phone) and its single-use onboarding link."""
    try:
        invite = await create_invited_client(db, current_user.tenant_id, payload)
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise ConflictError(
            title="Already on File",
            message="A client with this phone number already exists.",
        )
    await invalidate_client_cache(current_user.tenant_id)
    await set_rls_context(db, tenant_id=current_user.tenant_id, user_id=current_user.id)
    await db.refresh(invite)
    return invite


@router.get("/clients/{client_id}/invite", response_model=ClientInviteOut)
@limiter.limit("60/minute")
async def get_client_invite(
    request: Request,
    client_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_active_subscription),
):
    """The current link of an Invited client (it may have expired)."""
    client = await get_authorized_client_async(client_id, current_user, db)
    assert_invited(client)
    links = await open_links(db, client)
    if not links:
        raise NotFoundError(
            title="No Link",
            message="This client has no invite link. Make a new one.",
        )
    return links[0]


@router.post("/clients/{client_id}/invite", response_model=ClientInviteOut, status_code=status.HTTP_201_CREATED)
@limiter.limit("20/minute")
async def renew_client_invite(
    request: Request,
    client_id: int,
    payload: ClientInviteCreate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_active_subscription),
):
    """A new link for an Invited client, with the name and phone as typed
    now. Their old link stops working."""
    client = await get_authorized_client_async(client_id, current_user, db)
    try:
        invite = await renew_invite(db, client, payload)
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise ConflictError(
            title="Already on File",
            message="A client with this phone number already exists.",
        )
    await invalidate_client_cache(current_user.tenant_id)
    await set_rls_context(db, tenant_id=current_user.tenant_id, user_id=current_user.id)
    await db.refresh(invite)
    return invite


@router.get("/clients/invites", response_model=list[ClientInviteOut])
@limiter.limit("30/minute")
async def list_invites(
    request: Request,
    limit: int = 50,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    stmt = (
        select(ClientInvite)
        .where(ClientInvite.tenant_id == current_user.tenant_id)
        .order_by(ClientInvite.created_at.desc())
        .limit(min(limit, 200))
    )
    return (await db.execute(stmt)).scalars().all()


@router.delete("/clients/invites/{invite_id}", status_code=status.HTTP_200_OK)
@limiter.limit("20/minute")
async def revoke_invite(
    request: Request,
    invite_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_active_subscription),
):
    """✅ Kill a live link. Accepted invites cannot be revoked (they're history)."""
    stmt = select(ClientInvite).where(
        ClientInvite.id == invite_id,
        ClientInvite.tenant_id == current_user.tenant_id,
    )
    invite = (await db.execute(stmt)).scalars().first()

    if not invite:
        raise NotFoundError(
            title="Invite Not Found",
            message="We couldn't find this invite. It may have already been removed.",
        )
    if invite.status == ClientInviteStatus.accepted:
        raise BadRequestError(
            title="Invite Already Used",
            message="This invite was already used and cannot be revoked.",
        )

    # ✅ ORPHAN CLEANUP: delete uploaded files, free the documents
    await release_invite_files(db, invite)

    invite.status = ClientInviteStatus.revoked
    await db.commit()
    return success(
        title="Invite Revoked",
        message="The onboarding link has been deactivated. Any uploaded files were cleaned up.",
    )


# ── PUBLIC SIDE (no auth) ───────────────────────────────────────────────────

@router.get("/clients/invite/{token}", response_model=PublicInvitePreviewOut)
@limiter.limit("30/minute")
async def preview_invite(
    request: Request,
    token: str,
    db: AsyncSession = Depends(get_db),
):
    """✅ Branding for the public intake page. Dead links → 410 Gone."""
    await set_public_rls_context(db, token)
    invite = (await db.execute(
        select(ClientInvite).where(ClientInvite.token == token)
    )).scalars().first()

    _invite_live_or_raise(invite)

    await set_rls_context(db, tenant_id=invite.tenant_id)
    stmt = select(ClientInvite).options(
        selectinload(ClientInvite.tenant).selectinload(Tenant.profile)
    ).where(ClientInvite.token == token)
    invite = (await db.execute(stmt)).scalars().unique().first()

    tenant = invite.tenant
    profile = tenant.profile if tenant else None
    # The Invited row's name and phone start the form (the person can change them).
    invited = None
    if invite.client_id:
        invited = (await db.execute(select(Client).where(
            Client.id == invite.client_id,
            Client.tenant_id == invite.tenant_id,
            Client.is_invited.is_(True),
        ))).scalars().first()
    return PublicInvitePreviewOut(
        tenant_name=tenant.name if tenant else "the agency",
        tenant_logo_url=profile.logo_url if profile else None,
        tenant_phone=profile.phone if profile else None,
        tenant_email=profile.email if profile else None,
        expires_at=invite.expires_at,
        first_name=invited.first_name if invited else None,
        last_name=invited.last_name if invited else None,
        phone=invited.phone if invited else None,
    )


@router.post("/clients/invite/{token}", response_model=ClientOut, status_code=status.HTTP_201_CREATED)
@limiter.limit("10/minute")
async def submit_invite(
    request: Request,
    token: str,
    payload: ClientIntakeCreate,
    db: AsyncSession = Depends(get_db),
):
    """
    ✅ Public intake submission.

    ✅ PARITY WITH management.py::create_client:
      - The client-owned driver block is stored INLINE on the client row
        (driver_full_name / driver_phone / driver_id_number / driver_dl_number /
        driver_dl_expiry / driver_dl_issued_date), NOT as a linked Driver.
      - Driver document URLs are copied from invite.uploaded_files onto the
        inline driver_id_image_front / driver_dl_image_front columns — the
        exact columns the KYC gate (lifecycle.py::activate_client) reads.
      - After this commit, ClientOut.driver is fully populated and
        activation works without any manual re-entry.
    """
    await set_public_rls_context(db, token)

    # ✅ Eagerly load tenant to prevent MissingGreenlet lazy-load errors
    stmt = (
        select(ClientInvite)
        .options(selectinload(ClientInvite.tenant))
        .where(ClientInvite.token == token)
        .with_for_update()
    )
    invite = (await db.execute(stmt)).scalars().first()

    _invite_live_or_raise(invite)
    await set_rls_context(db, tenant_id=invite.tenant_id)

    # The Invited row this link fills in (none on older and quotation links).
    invited = None
    if invite.client_id:
        invited = (await db.execute(select(Client).where(
            Client.id == invite.client_id,
            Client.tenant_id == invite.tenant_id,
            Client.is_invited.is_(True),
        ).with_for_update())).scalars().first()
        if invited is None:
            raise GoneError(
                title="Invite Already Used or Revoked",
                message="This invite has already been used or was revoked. Ask the agency for a new link.",
                action=_PUBLIC_HOME,
            )

    # 1) CROSS-ENTITY IDENTITY CHECKS
    conflicts = await collect_client_identity_conflicts(
        db,
        invite.tenant_id,
        phone=payload.phone,
        email=payload.email,
        id_type=payload.id_type,
        id_number=payload.id_number,
        dl_number=payload.dl_number,
        exclude_client_id=invited.id if invited else None,
    )
    if conflicts:
        raise _conflict_error(conflicts)

    # 1b) DOCUMENT CHECK — invite uploads are only checked against real people
    #     at upload time; someone may have registered the same document since.
    await _adopt_legacy_invite_documents(db, invite)
    invite_docs = (await db.execute(
        select(DocumentRegistry).where(
            *_invite_documents(invite), DocumentRegistry.is_active.is_(True)
        )
    )).scalars().all()
    for doc in invite_docs:
        await assert_no_cross_owner_duplicate(
            db,
            tenant_id=invite.tenant_id,
            owner_type=INVITE_OWNER_TYPE,
            owner_id=invite.id,
            file_hash=doc.file_hash,
            slot=doc.slot,
        )

    # 2) SOFT FLAGS
    is_flagged, flag_notes = await compute_risk_flags(
        db,
        invite.tenant_id,
        own_phone=payload.phone,
        next_of_kin_phone=payload.next_of_kin_phone,
        exclude_client_id=invited.id if invited else None,
    )

    # 3) Optional legacy uploads. Documents are never required at intake;
    #    the verification flow owns all document and driving checks.
    uploaded_files = invite.uploaded_files or {}

    # 4) BUILD CLIENT DATA — mirrors management.py::create_client
    #    Portal access is the agency's call (invite-portal), never the
    #    public form's: password / is_portal_user are not taken from intake.
    client_data = payload.model_dump(exclude={"driver", "password", "is_portal_user"})
    client_data["full_name"] = _concat_full_name(payload.first_name, payload.last_name)

    # ✅ Client documents — copy from invite.uploaded_files
    if "id_front" in uploaded_files:
        client_data["id_image_front"] = uploaded_files["id_front"]
    if "dl_front" in uploaded_files:
        client_data["dl_image_front"] = uploaded_files["dl_front"]
    if "avatar" in uploaded_files:
        client_data["avatar_image"] = uploaded_files["avatar"]

    # ✅ Client-owned driver block — written INLINE (management.py parity)
    if payload.driving_arrangement == "own_driver" and payload.driver:
        client_data["driver_full_name"] = payload.driver.full_name
        client_data["driver_phone"] = payload.driver.phone
        client_data["driver_id_number"] = payload.driver.id_number
        client_data["driver_dl_number"] = payload.driver.dl_number
        client_data["driver_dl_expiry"] = payload.driver.dl_expiry
        client_data["driver_dl_issued_date"] = payload.driver.dl_issued_date

        # ✅ Driver document URLs → inline columns (KYC gate reads these)
        if "driver_id_front" in uploaded_files:
            client_data["driver_id_image_front"] = uploaded_files["driver_id_front"]
        if "driver_dl_front" in uploaded_files:
            client_data["driver_dl_image_front"] = uploaded_files["driver_dl_front"]

    if invited is not None:
        # Fill in the Invited row: it becomes a normal pending client.
        client = invited
        for field, value in client_data.items():
            setattr(client, field, value)
        client.status = ClientStatus.pending
        client.is_flagged = is_flagged
        client.flag_notes = flag_notes
        client.is_invited = False
        client.invite_expires_at = None
    else:
        client = Client(
            tenant_id=invite.tenant_id,
            status=ClientStatus.pending,
            is_flagged=is_flagged,
            flag_notes=flag_notes,
            **client_data,
        )
        db.add(client)

    try:
        await db.flush()

        # ✅ Hand the invite's documents to the new client, inside this
        #    agency only. Uploads the client record doesn't use (e.g. driver
        #    documents when there is no personal driver) are released.
        used_urls = [
            url for url in (
                client_data.get("id_image_front"),
                client_data.get("dl_image_front"),
                client_data.get("avatar_image"),
                client_data.get("driver_id_image_front"),
                client_data.get("driver_dl_image_front"),
            ) if url
        ]
        await db.execute(
            update(DocumentRegistry)
            .where(
                *_invite_documents(invite),
                DocumentRegistry.is_active.is_(True),
                DocumentRegistry.file_ref.not_in(used_urls),
            )
            .values(is_active=False)
        )
        await db.execute(
            update(DocumentRegistry)
            .where(*_invite_documents(invite))
            .values(owner_type="client", owner_id=client.id)
        )
        unused_urls = [url for url in uploaded_files.values() if url and url not in used_urls]

        # ✅ Mark invite accepted
        invite.status = ClientInviteStatus.accepted
        invite.accepted_client_id = client.id
        invite.uploaded_files = None
        # The quotation this person accepted: its link, or (after a New link)
        # any earlier link of the same Invited row.
        quote_tokens = [token]
        if invited is not None:
            quote_tokens += (await db.execute(
                select(ClientInvite.token).where(
                    ClientInvite.client_id == invited.id,
                    ClientInvite.tenant_id == invite.tenant_id,
                )
            )).scalars().all()
        quotation = (await db.execute(
            select(Quotation).where(
                Quotation.share_token.in_(quote_tokens),
                Quotation.tenant_id == invite.tenant_id,
                Quotation.status == QuotationStatus.accepted,
            ).with_for_update()
        )).scalars().first()
        if quotation is not None and quotation.client_id is None:
            quotation.client_id = client.id
        await db.commit()
        # The agency's client list is cached; clear it so the new client
        # shows on the dashboard straight away, not after the cache expires.
        await invalidate_client_cache(invite.tenant_id)
        for url in unused_urls:
            try:
                delete_file(url, tenant_id=invite.tenant_id)
            except Exception:
                pass
    except IntegrityError:
        await db.rollback()
        raise ConflictError(
            title="Client Already Exists",
            message="A client with these details already exists. Contact the agency if this is you.",
            action=_PUBLIC_HOME,
        )

    await set_rls_context(db, tenant_id=client.tenant_id)
    await db.refresh(client)
    return client


# ─── PUBLIC DOCUMENT UPLOADS (Token-Scoped, Secure Ingest) ───────────────────

@router.post("/clients/invite/{token}/upload", status_code=status.HTTP_201_CREATED)
@limiter.limit("60/minute")
async def upload_invite_document(
    request: Request,
    token: str,
    file: UploadFile = File(...),
    field: str = Query(
        ...,
        description="avatar | id_front | dl_front | driver_id_front | driver_dl_front",
    ),
    db: AsyncSession = Depends(get_db),
):
    """
    ✅ PUBLIC: Upload a document with forensic stamping + registry guard.

    ✅ Driver slots (driver_id_front, driver_dl_front) are accepted
    unconditionally here. Whether they're consumed depends on the
    driving_arrangement declared on the eventual submit payload.
    Extra driver docs uploaded on a non-own_driver invite are harmlessly
    orphaned at submit time — the DB columns won't be written.
    """
    await set_public_rls_context(db, token)

    # ✅ Eagerly load tenant to prevent MissingGreenlet lazy-load errors
    stmt = (
        select(ClientInvite)
        .options(selectinload(ClientInvite.tenant))
        .where(ClientInvite.token == token)
        .with_for_update()
    )
    invite = (await db.execute(stmt)).scalars().first()

    _invite_live_or_raise(invite)
    await set_rls_context(db, tenant_id=invite.tenant_id)

    if field not in VALID_UPLOAD_FIELDS:
        raise ValidationFailedError(
            title="Invalid Document Slot",
            message=(
                f"Unknown upload field. Must be one of: "
                f"{', '.join(sorted(VALID_UPLOAD_FIELDS))}"
            ),
            field_errors={
                "field": (
                    "Must be one of: avatar, id_front, dl_front, "
                    "driver_id_front, driver_dl_front"
                )
            },
        )

    # Content-type guard — avatar is image-only; everything else allows PDF
    allow_pdf = field in _PDF_ALLOWED_FIELDS
    _assert_upload_content_type(file, allow_pdf=allow_pdf)

    # ✅ Use "compliance" category for all compliance docs; avatar for profile pic
    category = "avatar" if field == "avatar" else "compliance"

    try:
        await _adopt_legacy_invite_documents(db, invite)
        file_url = await ingest_document(
            file,
            db=db,
            tenant_id=invite.tenant_id,
            owner_type=INVITE_OWNER_TYPE,
            owner_id=invite.id,
            slot=field,
            tenant_name=invite.tenant.name if invite.tenant else "Agency",
            category=category,
        )

        # ✅ SLOT UPSERT — stored in invite.uploaded_files
        uploaded = dict(invite.uploaded_files or {})
        old_url = uploaded.get(field)
        uploaded[field] = file_url
        invite.uploaded_files = uploaded
        await db.commit()

        # Clean up old file if replaced
        if old_url and old_url != file_url:
            try:
                delete_file(old_url, tenant_id=invite.tenant_id)
            except Exception:
                pass

        return success_with_data(
            title="Document Received",
            message="Your document was uploaded successfully.",
            data={"url": file_url, "field": field},
        )
    except AppException:
        raise
    except Exception as e:
        print(f"❌ Invite upload failed for field={field}: {type(e).__name__}: {e}")
        raise ServerError(
            title="Upload Failed",
            message=f"Failed to upload {field}. Please try again.",
        )
