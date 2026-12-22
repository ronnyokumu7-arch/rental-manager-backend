"""Shared rules for partner contracts, used by the agency and the partner portal.

The flow (see ``PartnerContract``): the agency sends a contract, the partner
reads it and signs (or asks for changes), then the agency countersigns, which
starts the partnership. Or the agency uploads a paper copy both signed.
"""
import base64
import binascii
import io
import re
from datetime import date, datetime, timedelta
from typing import Optional

from fastapi import Request, UploadFile
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import BadRequestError, NotFoundError
from app.partners.contract_terms import terms_hash
from app.partners.models import (
    PartnerAgreement,
    PartnerAgreementStatus,
    PartnerContract,
)
from app.routers.files import SIGNED_URL_TTL_SECONDS, stored_file_response
from app.services.storage import get_backend, upload_file

OPEN_STATUSES = ("sent", "changes_requested", "partner_signed")
MAX_BACKDATE = timedelta(days=365)
MAX_FUTURE = timedelta(days=90)
MAX_SIGNATURE_BYTES = 1_000_000
_PNG = b"\x89PNG\r\n\x1a\n"
_STORED = re.compile(r"/api/v1/files/tenant_(\d+)/(compliance|contract)/([A-Za-z0-9_.-]+)$")


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SignIn(_Strict):
    """No name in here: the signer's name always comes from the logged-in account."""

    signature: str = Field(..., min_length=20, max_length=1_500_000)  # data:image/png;base64,...
    agree: bool


def signer_name(full_name: str) -> str:
    """The name printed under a signature, taken from the signer's own account."""
    return " ".join((full_name or "").split())[:255]


class ContractOut(BaseModel):
    """What both sides see about a contract. Holds no client data or client prices."""

    id: int
    reference: str
    kind: str = "contract"  # contract | addendum | notice
    parent_reference: Optional[str] = None  # the contract an add-on or notice belongs to
    method: str
    status: str
    version: int = 1
    starts_on: date
    terms: Optional[dict] = None
    fingerprint: Optional[str] = None
    has_document: bool
    sent_at: Optional[datetime] = None
    partner_note: Optional[str] = None
    changes_requested_at: Optional[datetime] = None
    partner_signed_at: Optional[datetime] = None
    partner_signer_name: Optional[str] = None
    agency_signed_at: Optional[datetime] = None
    agency_signer_name: Optional[str] = None
    cancelled_at: Optional[datetime] = None
    cancel_reason: Optional[str] = None
    created_at: datetime


def reference(contract: PartnerContract) -> str:
    return f"PC-{contract.id:05d}"


def doc_name(contract: PartnerContract) -> str:
    """How to call this document in messages."""
    return {"addendum": "add-on", "notice": "notice"}.get(contract.kind, "contract")


def contract_out(contract: PartnerContract) -> ContractOut:
    return ContractOut(
        id=contract.id,
        reference=reference(contract),
        kind=contract.kind or "contract",
        parent_reference=f"PC-{contract.parent_id:05d}" if contract.parent_id else None,
        method=contract.method,
        status=contract.status,
        version=contract.version or 1,
        starts_on=contract.starts_on,
        terms=contract.terms,
        fingerprint=contract.terms_hash[:16].upper() if contract.terms_hash else None,
        has_document=bool(contract.document_url),
        sent_at=contract.sent_at,
        partner_note=contract.partner_note,
        changes_requested_at=contract.changes_requested_at,
        partner_signed_at=contract.partner_signed_at,
        partner_signer_name=contract.partner_signer_name,
        agency_signed_at=contract.agency_signed_at,
        agency_signer_name=contract.agency_signer_name,
        cancelled_at=contract.cancelled_at,
        cancel_reason=contract.cancel_reason,
        created_at=contract.created_at,
    )


def check_intact(contract: PartnerContract) -> None:
    """Refuse to sign wording that no longer matches its fingerprint."""
    if contract.method == "digital" and terms_hash(contract.terms or {}) != contract.terms_hash:
        raise BadRequestError(
            title="Contract changed",
            message="This contract's wording no longer matches what was sent. Ask the agency to send it again.",
        )


def check_start_date(starts_on: date, today: date, previous: Optional[PartnerAgreement]) -> None:
    if not today - MAX_BACKDATE <= starts_on <= today + MAX_FUTURE:
        raise BadRequestError(
            title="Start date out of range",
            message="Choose a start date within the last 12 months or the next 90 days.",
            field_errors={"starts_on": "Within the last 12 months or the next 90 days"},
        )
    if previous is not None and previous.ended_on and starts_on <= previous.ended_on:
        raise BadRequestError(
            title="Overlapping agreement",
            message=f"The previous agreement ran until {previous.ended_on:%d %b %Y}. Start the new one after that.",
            field_errors={"starts_on": "After the previous agreement"},
        )


def decode_signature(data_url: str) -> bytes:
    header, sep, b64 = data_url.partition(",")
    if not sep or not header.startswith("data:image/png"):
        raise BadRequestError(title="Invalid signature", message="Please sign again.", field_errors={"signature": "Sign again"})
    try:
        data = base64.b64decode(b64, validate=True)
    except (binascii.Error, ValueError):
        raise BadRequestError(title="Invalid signature", message="The signature couldn't be read. Please sign again.")
    if not data.startswith(_PNG) or len(data) > MAX_SIGNATURE_BYTES:
        raise BadRequestError(title="Invalid signature", message="The signature couldn't be read. Please sign again.")
    return data


async def store_signature(data: bytes, tenant_id: int, label: str) -> str:
    file = UploadFile(filename=f"{label}.png", file=io.BytesIO(data), size=len(data), headers={"content-type": "image/png"})
    return await upload_file(file, tenant_id, "compliance")


def client_ip(request: Request) -> Optional[str]:
    forwarded = request.headers.get("x-forwarded-for", "")
    ip = forwarded.split(",")[0].strip() if forwarded else (request.client.host if request.client else None)
    return ip[:64] if ip else None


def stored_document_response(stored: Optional[str], tenant_id: int, link: bool):
    """Serve a paper contract scan, but only from this agency's own folders."""
    match = _STORED.search(stored or "")
    if match is None or int(match.group(1)) != tenant_id:
        raise NotFoundError(title="No document", message="There is no signed copy attached to this contract.")
    folder_tenant, category, filename = int(match.group(1)), match.group(2), match.group(3)
    if link:
        signed = get_backend().signed_url(f"tenant_{folder_tenant}/{category}/{filename}", ttl_seconds=SIGNED_URL_TTL_SECONDS)
        return JSONResponse(content={"url": signed}, headers={"Cache-Control": "no-store, private", "Pragma": "no-cache"})
    return stored_file_response(folder_tenant, category, filename)


async def open_contract(db: AsyncSession, tenant_id: int, partner_id: int) -> Optional[PartnerContract]:
    return (
        await db.execute(
            select(PartnerContract).where(
                PartnerContract.tenant_id == tenant_id,
                PartnerContract.partner_id == partner_id,
                PartnerContract.status.in_(OPEN_STATUSES),
            )
        )
    ).scalar_one_or_none()


async def signed_contract(db: AsyncSession, tenant_id: int, partner_id: int) -> Optional[PartnerContract]:
    """The signed contract (not an add-on or notice) behind the running partnership, if any.

    A partnership that went live before contracts existed has none: its cars and
    rates still change straight away. One with a signed contract changes only
    through add-ons.
    """
    return (
        await db.execute(
            select(PartnerContract)
            .join(PartnerAgreement, PartnerAgreement.id == PartnerContract.agreement_id)
            .where(
                PartnerContract.tenant_id == tenant_id,
                PartnerContract.partner_id == partner_id,
                PartnerContract.kind == "contract",
                PartnerContract.status == "signed",
                PartnerAgreement.tenant_id == tenant_id,
                PartnerAgreement.status == PartnerAgreementStatus.active,
            )
            .order_by(PartnerContract.id.desc())
            .limit(1)
        )
    ).scalar_one_or_none()


async def ensure_cars_can_change(db: AsyncSession, tenant_id: int, partner_id: int) -> None:
    """Cars and rates can't change while a contract listing them is out for signature."""
    contract = await open_contract(db, tenant_id, partner_id)
    if contract is not None and contract.status in ("sent", "partner_signed"):
        raise BadRequestError(
            title="Waiting for signatures",
            message=f"{reference(contract)} lists this partner's cars and rates. "
            f"Cancel that {doc_name(contract)} first, make the change, then send it again.",
        )


async def list_contracts(db: AsyncSession, tenant_id: int, partner_id: int) -> list[PartnerContract]:
    return list(
        (
            await db.execute(
                select(PartnerContract)
                .where(PartnerContract.tenant_id == tenant_id, PartnerContract.partner_id == partner_id)
                .order_by(PartnerContract.created_at.desc(), PartnerContract.id.desc())
            )
        ).scalars().all()
    )


async def get_contract(
    db: AsyncSession, tenant_id: int, partner_id: int, contract_id: int, *, for_update: bool = False
) -> PartnerContract:
    stmt = select(PartnerContract).where(
        PartnerContract.id == contract_id,
        PartnerContract.tenant_id == tenant_id,
        PartnerContract.partner_id == partner_id,
    )
    if for_update:
        stmt = stmt.with_for_update()
    contract = (await db.execute(stmt)).scalar_one_or_none()
    if contract is None:
        raise NotFoundError(title="Contract not found", message="This contract doesn't exist.")
    return contract


def is_live(agreement: Optional[PartnerAgreement]) -> bool:
    return agreement is not None and agreement.status == PartnerAgreementStatus.active
