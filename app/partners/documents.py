"""Car documents (insurance certificate, inspection report, service record).

One place for the upload rules and for safely opening a stored file, used by
the partner's own cars and by new cars they offer. Files live in the agency's
compliance folder; a stored link is only ever served if it points there.
"""
import re
from typing import Optional

from fastapi import UploadFile
from fastapi.responses import JSONResponse

from app.core.errors import BadRequestError, NotFoundError
from app.routers.files import SIGNED_URL_TTL_SECONDS, stored_file_response
from app.services.storage import get_backend, upload_file

MAX_DOCUMENT_BYTES = 10 * 1024 * 1024
DOCUMENT_TYPES = {"application/pdf", "image/jpeg", "image/png", "image/webp", "image/heic", "image/heif"}
DOCUMENT_LABEL = {"insurance": "insurance document", "inspection": "inspection report", "service": "service record"}
_STORED = re.compile(r"/api/v1/files/tenant_(\d+)/(compliance)/([A-Za-z0-9_.-]+)$")


async def store_document(file: UploadFile, tenant_id: int) -> str:
    """Check the file and save it in the agency's compliance folder. Returns its stored link."""
    if file.content_type not in DOCUMENT_TYPES:
        raise BadRequestError(title="File type not supported", message="Upload a PDF or a photo (JPG, PNG, WebP or HEIC).")
    if file.size is not None and file.size > MAX_DOCUMENT_BYTES:
        raise BadRequestError(title="File too large", message="The file is over 10 MB. Please upload a smaller copy.")
    return await upload_file(file, tenant_id, "compliance")


def document_response(stored: Optional[str], tenant_id: int, link: bool):
    """Serve a stored document, but only from this agency's compliance folder.

    ``link=True`` returns ``{"url": signed-or-null}`` (cloud storage gives a short-lived link);
    otherwise the file itself.
    """
    match = _STORED.search(stored or "")
    if match is None or int(match.group(1)) != tenant_id:
        raise NotFoundError(title="No document yet", message="There is no document here yet.")
    folder_tenant, category, filename = int(match.group(1)), match.group(2), match.group(3)
    if link:
        signed = get_backend().signed_url(f"tenant_{folder_tenant}/{category}/{filename}", ttl_seconds=SIGNED_URL_TTL_SECONDS)
        return JSONResponse(content={"url": signed}, headers={"Cache-Control": "no-store, private", "Pragma": "no-cache"})
    return stored_file_response(folder_tenant, category, filename)


MAX_SERVICE_INTERVAL_KM = 100_000


def check_next_service(next_km: Optional[int], current_km: Optional[int]) -> None:
    """The next service must be ahead of the car's mileage, and within a sensible interval."""
    if next_km is None:
        return
    current = current_km or 0
    if next_km <= current:
        raise BadRequestError(
            title="Check the next service",
            message=f"The next service must be above the mileage now ({current:,} km).",
            field_errors={"next_service_km": "Must be above the mileage now"},
        )
    if next_km - current > MAX_SERVICE_INTERVAL_KM:
        raise BadRequestError(
            title="Check the next service",
            message=f"That's more than {MAX_SERVICE_INTERVAL_KM:,} km from now. Check the number on the service record.",
            field_errors={"next_service_km": "Too far ahead"},
        )
