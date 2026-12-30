"""Originals of signed contracts, and the public check page's answers.

Straight after a client signs, the contract is drawn once more and that PDF is kept
as the original (private storage), with its SHA-256 fingerprint and the official
seal code printed on it (contract_seal). Every later print of that version reuses
the saved seal code. A newer version of the same booking makes older ones expired;
they are never changed.

The public check page (/check/<check_token>, the QR on signed Premium contracts)
shows every version with its status. Anyone holding a printed copy can type the
seal code printed on it: a match says which version it is and whether it is still
valid, and opens the original PDF. A photo of the QR alone shows no personal data
beyond the renter's initial and surname.

Only contracts signed after this existed have an original: the page says so for
older ones (it never makes one up from today's data).
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.models.contract_originals import ContractOriginal
from app.models.contract_versions import ContractVersion
from app.models.contracts import Contract, ContractStatus
from app.services import contract_seal

logger = logging.getLogger(__name__)

CATEGORY = "contract"

VALID = "valid"
EXPIRED = "expired"
AWAITING = "awaiting_signature"
CANCELLED = "cancelled"


def eligible(contract: Any) -> bool:
    """Signed after originals were kept: the signing recorded its template."""
    return bool(getattr(contract, "signed_by_client", False)) and bool(getattr(contract, "template", None))


async def original_of(db: AsyncSession, contract_id: int, version: int) -> Optional[ContractOriginal]:
    return (
        await db.execute(
            select(ContractOriginal).where(
                ContractOriginal.contract_id == contract_id, ContractOriginal.version == version
            )
        )
    ).scalars().first()


async def stored_code(db: AsyncSession, contract_id: int, version: int) -> Optional[str]:
    """The seal code saved with this version's original, if there is one."""
    kept = await original_of(db, contract_id, version)
    return kept.seal_code if kept else None


# ------------------------------------------------------------------ storage
async def _store(tenant_id: int, pdf: bytes) -> str:
    from app.services.storage import _get_api_url_base, _get_tenant_folder, get_backend

    folder = _get_tenant_folder(tenant_id, CATEGORY)
    name = f"{uuid.uuid4().hex}.pdf"
    await get_backend().upload(pdf, folder, name, CATEGORY)
    return f"{_get_api_url_base()}/api/v1/files/{folder}/{name}"


def _read_url(url: str) -> Optional[bytes]:
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "RentalGarage/1.0"})
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.read()
    except Exception as e:
        # The error only: a signed link must never reach the logs.
        logger.info("A link to a kept original did not open: %s", type(e).__name__ + ": " + str(getattr(e, "code", "")))
        return None


def _cloud_links(relative: str) -> list[tuple[str, str]]:
    """Every way Cloudinary may hand back a kept PDF, as (name, link).

    An upload with resource_type="auto" files a PDF as an image, not as raw, and
    accounts block delivering PDFs by default. The download API is signed with
    the account key and is not bound by that block, so it is tried too. The
    fingerprint check in fetch() decides which answer counts.
    """
    import time

    import cloudinary.utils as cu

    from app.services.storage import get_backend

    links: list[tuple[str, str]] = []
    signed = get_backend().signed_url(relative, ttl_seconds=120)
    if signed:
        links.append(("signed-raw", signed))
    parts = relative.split("/")
    if get_backend().name != "cloudinary" or len(parts) != 3 or ".." in relative:
        return links
    stem = "rental/" + "/".join(parts[:2]) + "/" + parts[2].rsplit(".", 1)[0]
    expires = int(time.time()) + 120
    tries = [
        ("download-image", lambda: cu.private_download_url(stem, "pdf", resource_type="image", type="authenticated", expires_at=expires)),
        ("download-raw", lambda: cu.private_download_url(f"{stem}.pdf", "", resource_type="raw", type="authenticated", expires_at=expires)),
        ("signed-image", lambda: cu.cloudinary_url(stem, resource_type="image", type="authenticated", format="pdf", sign_url=True, secure=True)[0]),
    ]
    for name, build in tries:
        try:
            links.append((name, build()))
        except Exception:
            continue
    return links


async def fetch(original: ContractOriginal) -> Optional[bytes]:
    """The original's bytes, only if they still match the saved fingerprint."""
    prefix = f"{get_settings().public_url_base.rstrip('/')}/api/v1/files/"
    if not original.file_url.startswith(prefix):
        return None
    relative = original.file_url[len(prefix):].lstrip("/")
    data = None
    loop = asyncio.get_running_loop()
    for name, link in _cloud_links(relative):
        got = await loop.run_in_executor(None, _read_url, link)
        if got is not None and hashlib.sha256(got).hexdigest() == original.sha256:
            if name != "signed-raw":
                logger.info("Kept original %s opened by %s", original.id, name)
            return got
    if data is None:
        root = Path(get_settings().uploads_dir).resolve()
        path = (root / relative).resolve()
        try:
            path.relative_to(root)
            data = path.read_bytes() if path.is_file() else None
        except (ValueError, OSError):
            data = None
    if data is None or hashlib.sha256(data).hexdigest() != original.sha256:
        if data is not None:
            logger.error("Kept original %s does not match its fingerprint", original.id)
        else:
            logger.warning("Kept original %s could not be opened by any route", original.id)
        return None
    return data


# ------------------------------------------------------------------ keeping
async def keep(db: AsyncSession, contract: Contract) -> Optional[ContractOriginal]:
    """Save this signed version's original once. Returns it (new or already kept)."""
    if not eligible(contract):
        return None
    version = contract.version or 1
    existing = await original_of(db, contract.id, version)
    if existing:
        return existing
    from app.services.contract_pdf import generate_contract_pdf

    code = contract_seal.code(contract)
    pdf = await generate_contract_pdf(contract, db)
    url = await _store(contract.tenant_id, pdf)
    original = ContractOriginal(
        tenant_id=contract.tenant_id, contract_id=contract.id, booking_id=contract.booking_id, version=version,
        seal_code=code, sha256=hashlib.sha256(pdf).hexdigest(), file_url=url, size_bytes=len(pdf),
        template=contract.template, signed_at=contract.client_signed_at,
    )
    db.add(original)
    await db.flush()
    return original


async def keep_in_background(contract_id: int, tenant_id: int, origin: Optional[str]) -> None:
    """After the signing reply: draw and save the original, in the look the client
    signed on (the address they signed from decides Royride's own look)."""
    from app.core import brand
    from app.db.database import AsyncSessionLocal, set_rls_context

    token = brand.use_brand_for_request(origin)
    try:
        async with AsyncSessionLocal() as db:
            await set_rls_context(db, tenant_id=tenant_id)
            contract = await db.get(Contract, contract_id)
            if contract is None:
                return
            try:
                await keep(db, contract)
                await db.commit()
            except Exception:
                await db.rollback()
                logger.exception("Saving the original of contract %s failed", contract_id)
    finally:
        brand.reset_brand(token)


# ------------------------------------------------------------- what is valid
def _status_now(contract: Contract) -> str:
    if contract.status == ContractStatus.void:
        return CANCELLED
    if contract.signed_by_client:
        return VALID
    return AWAITING


async def versions(db: AsyncSession, contract: Contract) -> list[dict]:
    """Every version, newest first: its status and whether its original is kept."""
    kept = (
        await db.execute(
            select(ContractVersion).where(ContractVersion.contract_id == contract.id)
            .order_by(ContractVersion.version.desc())
        )
    ).scalars().all()
    originals = {
        o.version: o for o in (
            await db.execute(select(ContractOriginal).where(ContractOriginal.contract_id == contract.id))
        ).scalars().all()
    }
    current = contract.version or 1
    rows = [{
        "version": current,
        "status": _status_now(contract),
        "signed_at": contract.client_signed_at,
        "replaced_at": None,
        "has_original": current in originals,
    }]
    for v in kept:
        rows.append({
            "version": v.version,
            # A cancelled booking cancels every version; otherwise a newer one replaced it.
            "status": CANCELLED if contract.status == ContractStatus.void else EXPIRED,
            "signed_at": v.client_signed_at,
            "replaced_at": v.created_at,
            "has_original": v.version in originals,
        })
    return rows


def normal_code(text: str) -> str:
    """What someone typed, as a seal code: letters and digits only, in groups of 4."""
    c = re.sub(r"[^A-Z0-9]", "", (text or "").upper())
    return f"{c[:4]}-{c[4:8]}-{c[8:12]}" if len(c) == 12 else ""


async def match(db: AsyncSession, contract: Contract, typed: str) -> Optional[ContractOriginal]:
    """The original whose seal code was typed, or None."""
    code = normal_code(typed)
    if not code:
        return None
    return (
        await db.execute(
            select(ContractOriginal).where(
                ContractOriginal.contract_id == contract.id, ContractOriginal.seal_code == code
            )
        )
    ).scalars().first()
