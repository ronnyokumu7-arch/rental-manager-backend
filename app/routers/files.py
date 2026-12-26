"""
Authenticated file-serving endpoint.
Replaces public StaticFiles for sensitive tenant uploads (IDs, DLs, contracts).

Serving strategy:
- Cloudinary backend → 302 redirect to a short-lived signed URL (bandwidth
  offloaded from Render; tenant access still enforced here, first hop).
- Local backend      → stream bytes via FileResponse (dev / fallback).

Signed-URL exchange:
- Browsers/<img> tags cannot send the JWT Authorization header, so the
  frontend calls GET .../signed (authenticated) to swap the stored API URL
  for a short-lived signed Cloudinary URL, then renders that.

✅ ERROR SYSTEM: typed AppException subclasses (app.core.errors).
✅ AUDIT (Phase B): Removed manual CORS headers that conflicted with credentials mode.
"""
import mimetypes
from pathlib import Path

from fastapi import APIRouter, Depends, Request
from fastapi.responses import FileResponse, RedirectResponse, JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import AuthorizationError, BadRequestError, NotFoundError
from app.core.config import get_settings
from app.core.limiter import limiter
from app.db.database import get_db
from app.dependencies.auth import get_current_user
from app.models.users import User, UserRole
from app.services.storage import get_backend

router = APIRouter(prefix="/files", tags=["files"])
settings = get_settings()

# ✅ Signed URLs live for 10 minutes — enough to view, too short to leak.
SIGNED_URL_TTL_SECONDS = 600

# ✅ SECURITY: Valid categories (prevents arbitrary folder access)
# ✅ FIX: Added "vetting" to allow signed URL generation for vetting selfies
VALID_CATEGORIES = {"avatar", "compliance", "contract", "vetting", "misc", "vehicle"}


def _get_upload_dir() -> Path:
    """Returns the configured upload directory."""
    upload_dir = Path(settings.uploads_dir).resolve()
    return upload_dir


async def _enforce_access(
    current_user: User,
    tenant_id: int,
    category: str,
    filename: str,
    db: AsyncSession,
) -> None:
    """
    ✅ Shared safety checks for both routes:
    - Multi-tenancy enforcement (super admin bypasses)
    - Category allowlist
    - Filename path-traversal guard
    """
    if current_user.role != UserRole.super_admin:
        if current_user.tenant_id != tenant_id:
            raise AuthorizationError(
                title="Access Denied",
                message="You do not have access to files from this tenant.",
            )

    if category not in VALID_CATEGORIES:
        raise BadRequestError(
            title="Invalid Category",
            message="Invalid file category.",
        )

    if ".." in filename or "/" in filename or "\\" in filename:
        raise AuthorizationError(
            title="Invalid Filename",
            message="Invalid filename.",
        )


FILES_MARKER = "/api/v1/files/"


def signed_link_for_own_file(stored_url: str | None, tenant_id: int) -> str | None:
    """A short-lived link for one stored file of `tenant_id` (e.g. a client's own photo,
    for the client portal, whose pass can't use the staff routes above). The same checks
    as _enforce_access: the agency must match, a known category, a plain filename.
    None when it isn't such a file or the storage can't sign links."""
    if not stored_url or FILES_MARKER not in stored_url:
        return None
    path = stored_url.split(FILES_MARKER, 1)[1].split("?", 1)[0]
    parts = path.split("/")
    if len(parts) != 3 or parts[0] != f"tenant_{tenant_id}":
        return None
    _, category, filename = parts
    if category not in VALID_CATEGORIES or not filename or ".." in filename or "\\" in filename:
        return None
    return get_backend().signed_url(f"tenant_{tenant_id}/{category}/{filename}", ttl_seconds=SIGNED_URL_TTL_SECONDS)


def stored_file_response(tenant_id: int, category: str, filename: str):
    """Send a stored file. Callers MUST check access first; this only serves it.

    Cloudinary: redirect to a short-lived signed URL. Local disk: stream the file,
    refusing any path that resolves outside the upload folder.
    """
    # ✅ CLOUDINARY PATH: redirect to a short-lived signed URL.
    relative_path = f"tenant_{tenant_id}/{category}/{filename}"
    signed = get_backend().signed_url(relative_path, ttl_seconds=SIGNED_URL_TTL_SECONDS)
    if signed:
        return RedirectResponse(
            url=signed,
            status_code=302,
            headers={
                "Cache-Control": "private, max-age=300",
                "X-Content-Type-Options": "nosniff",
            },
        )

    # ─── LOCAL DISK FALLBACK (unchanged) ────────────────────────────────────
    upload_dir = _get_upload_dir()
    file_path = (upload_dir / f"tenant_{tenant_id}" / category / filename).resolve()

    # ✅ FINAL SAFETY CHECK: Ensure resolved path is strictly inside upload_dir
    try:
        file_path.relative_to(upload_dir)
    except ValueError:
        raise AuthorizationError(
            title="Access Denied",
            message="Access denied: invalid file path.",
        )

    if not file_path.exists() or not file_path.is_file():
        raise NotFoundError(
            title="File Not Found",
            message="File not found.",
        )

    # Determine content type safely
    content_type, _ = mimetypes.guess_type(str(file_path))
    if not content_type:
        content_type = "application/octet-stream"

    return FileResponse(
        path=str(file_path),
        media_type=content_type,
        headers={
            "Cache-Control": "private, max-age=3600",
            "X-Content-Type-Options": "nosniff",
        }
    )


@router.get("/tenant_{tenant_id}/{category}/{filename}")
@limiter.limit("120/minute")
async def serve_secure_file(
    request: Request,
    tenant_id: int,
    category: str,
    filename: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Serve a file ONLY if the authenticated user has access to the tenant that owns it.

    Access rules:
    - Super admins: can access any tenant's files
    - Tenant users: can ONLY access their own tenant's files
    - Unauthenticated: blocked (enforced by get_current_user dependency)
    """
    await _enforce_access(current_user, tenant_id, category, filename, db)

    return stored_file_response(tenant_id, category, filename)


@router.get("/tenant_{tenant_id}/{category}/{filename}/signed")
@limiter.limit("120/minute")
async def get_signed_file_url(
    request: Request,
    tenant_id: int,
    category: str,
    filename: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    ✅ SIGNED-URL EXCHANGE for private assets.

    Browsers and <img> tags cannot send the JWT Authorization header, so the
    frontend calls this authenticated endpoint to swap the stored API URL for
    a short-lived signed Cloudinary URL, then renders that.

    Same tenant-isolation checks as the serving endpoint.
    """
    await _enforce_access(current_user, tenant_id, category, filename, db)

    signed = get_backend().signed_url(
        f"tenant_{tenant_id}/{category}/{filename}",
        ttl_seconds=SIGNED_URL_TTL_SECONDS,
    )
    if not signed:
        raise NotFoundError(
            title="Unavailable",
            message="Signed URLs unavailable for this storage backend.",
        )

    # ✅ Phase B: Removed manual CORS headers. 
    # Setting `Access-Control-Allow-Origin: *` alongside `Access-Control-Allow-Credentials: true`
    # causes browsers to block the response. FastAPI's global CORSMiddleware handles this safely.
    return JSONResponse(
        content={"url": signed, "ttl_seconds": SIGNED_URL_TTL_SECONDS},
        headers={
            # ✅ Prevent carrier proxy caching (critical for signed URLs)
            "Cache-Control": "no-store, no-cache, must-revalidate, private",
            "Pragma": "no-cache",
        },
    )
