"""Company terms: the agency sends them and allows exceptions; the company's signatory reads
and signs them from a link, without signing in. Rules: app/companies/terms.py."""
import io
import logging
from datetime import datetime
from typing import Optional

from fastapi import APIRouter, Depends, Request, Response, UploadFile
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.companies import service, terms as rules, terms_pdf
from app.companies.models import Company, CompanyTerms
from app.companies.router import agency_admin, reader, staff
from app.companies.schemas import ReasonIn, _tidy
from app.core.errors import (
    AppException, BadRequestError, ConflictError, GoneError, NotFoundError, ServerError, navigate_action,
)
from app.core.limiter import limiter
from app.db.database import get_db, set_public_rls_context, set_rls_context
from app.models.notifications import NotificationPriority, NotificationType
from app.models.tenants import Tenant
from app.models.users import User
from app.services.cache import invalidate_booking_cache
from app.services.notification import NotificationService
from app.services.storage import upload_file

logger = logging.getLogger(__name__)
router = APIRouter(tags=["company terms"])
_HOME = navigate_action("Go Home", "/")


# ─── What the screens send and receive ──────────────────────────────────────

class TermsVersionOut(BaseModel):
    id: int
    version: int
    status: str
    sent_at: datetime
    signed_at: Optional[datetime]
    signer_name: Optional[str]
    signer_title: Optional[str]
    # Only on the version waiting to be signed, while its link works.
    link: Optional[str]
    link_expires_at: Optional[datetime]


class CompanyTermsOut(BaseModel):
    # unsigned, signed, changed or details (terms.state)
    state: str
    # Whether trips may start.
    in_force: bool
    send_to_name: Optional[str]
    send_to_phone: Optional[str]
    send_to_email: Optional[str]
    versions: list[TermsVersionOut]


class Clause(BaseModel):
    title: str
    content: str


class PartyOut(BaseModel):
    name: str
    registration_number: Optional[str] = None
    tax_id: Optional[str] = None
    address: Optional[str] = None
    phone: Optional[str] = None
    email: Optional[str] = None
    logo: Optional[str] = None


class PublicTermsOut(BaseModel):
    version: int
    status: str
    agency: PartyOut
    company: PartyOut
    clauses: list[Clause]
    # Sent back with the signature: what they read is what they sign.
    wording_hash: str
    suggested_name: Optional[str]
    suggested_title: Optional[str]
    signer_name: Optional[str]
    signer_title: Optional[str]
    signed_at: Optional[datetime]


class SignIn(BaseModel):
    signer_name: str = Field(..., min_length=3, max_length=255)
    signer_title: str = Field(..., min_length=2, max_length=120)
    authorised: bool
    wording_hash: str = Field(..., max_length=64)
    signature: str

    @field_validator("signer_name", "signer_title", mode="before")
    @classmethod
    def _text(cls, v):
        return _tidy(v) or ""


class AllowedOut(BaseModel):
    booking_id: int
    allowed_at: datetime


# ─── Agency side ────────────────────────────────────────────────────────────

async def _overview(db: AsyncSession, company: Company) -> CompanyTermsOut:
    rows = await rules.versions(db, company)
    signed = rules.newest_signed(rows)
    person = rules.signatory(company)
    return CompanyTermsOut(
        state=rules.state(signed, company, rules.fingerprint(await rules.wording(db, company.tenant_id))),
        in_force=rules.covers(signed, company),
        send_to_name=person.full_name if person else None, send_to_phone=person.phone if person else None,
        send_to_email=person.email if person else None,
        versions=[TermsVersionOut(
            id=t.id, version=t.version, status=t.status, sent_at=t.created_at, signed_at=t.signed_at,
            signer_name=t.signer_name, signer_title=t.signer_title,
            link=rules.link(t) if t.status == "sent" and rules.link_open(t) else None,
            link_expires_at=t.share_token_expires_at if t.status == "sent" else None,
        ) for t in rows],
    )


@router.get("/companies/{company_id}/terms", response_model=CompanyTermsOut)
async def company_terms(company_id: int, db: AsyncSession = Depends(get_db), user: User = Depends(reader)):
    return await _overview(db, await service.load(db, user.tenant_id, company_id))


@router.post("/companies/{company_id}/terms/send", response_model=CompanyTermsOut)
@limiter.limit("30/minute")
async def send_terms(
    request: Request, company_id: int, db: AsyncSession = Depends(get_db), user: User = Depends(staff),
):
    """A signing link, good for 30 days. Nothing is emailed: the agency shares the link."""
    company = await service.load(db, user.tenant_id, company_id, lock=True)
    await rules.send(db, company, user.id)
    await db.commit()
    return await _overview(db, await service.load(db, user.tenant_id, company_id))


def _pdf(company: Company, terms: CompanyTerms, content: bytes) -> Response:
    return Response(content=content, media_type="application/pdf", headers={
        "Content-Disposition": f'attachment; filename="{terms_pdf.file_name(company, terms)}"'})


@router.get("/companies/{company_id}/terms/{terms_id}/pdf")
@limiter.limit("20/minute")
async def terms_as_pdf(
    request: Request, company_id: int, terms_id: int, db: AsyncSession = Depends(get_db), user: User = Depends(reader),
):
    company = await service.load(db, user.tenant_id, company_id)
    terms = await rules.one(db, company, terms_id)
    return _pdf(company, terms, await terms_pdf.render(db, terms, company))


@router.post("/companies/trips/{booking_id}/allow-without-terms", response_model=AllowedOut)
@limiter.limit("20/minute")
async def allow_without_terms(
    request: Request, booking_id: int, payload: ReasonIn,
    db: AsyncSession = Depends(get_db), user: User = Depends(agency_admin),
):
    booking = await rules.allow_trip(db, user.tenant_id, booking_id, user.id, payload.reason)
    out = AllowedOut(booking_id=booking.id, allowed_at=booking.company_terms_waived_at)
    await db.commit()
    await invalidate_booking_cache(user.tenant_id)
    return out


# ─── The company's signatory, from the link ─────────────────────────────────

async def _by_token(db: AsyncSession, token: str, *, lock: bool = False) -> tuple[CompanyTerms, Company]:
    found = None
    if token and len(token) <= 36:
        await set_public_rls_context(db, token)
        found = (await db.execute(select(CompanyTerms).where(CompanyTerms.share_token == token))).scalars().first()
    if found is None:
        raise NotFoundError(
            title="Link No Longer Active",
            message="This link isn't active. Ask the rental agency for the current one.", action=_HOME)
    if not rules.link_open(found):
        raise GoneError(
            title="Link Expired", message="This link has expired. Ask the rental agency to send you a new one.", action=_HOME)
    await set_rls_context(db, tenant_id=found.tenant_id)
    company = await service.load(db, found.tenant_id, found.company_id, lock=lock)
    if lock:    # signed by someone else while this page was open?
        await db.refresh(found)
    return found, company


async def _public_view(db: AsyncSession, terms: CompanyTerms, company: Company) -> PublicTermsOut:
    doc, person = await rules.document(db, terms, company), rules.signatory(company)
    signed = terms.status == "signed"
    return PublicTermsOut(
        version=terms.version, status=terms.status, agency=PartyOut(**doc["parties"]["agency"]),
        company=PartyOut(**doc["parties"]["company"]), clauses=doc["clauses"], wording_hash=doc["hash"],
        suggested_name=person.full_name if person and not signed else None,
        suggested_title=person.job_title if person and not signed else None,
        signer_name=terms.signer_name, signer_title=terms.signer_title, signed_at=terms.signed_at,
    )


@router.get("/company-terms/public/{token}", response_model=PublicTermsOut)
@limiter.limit("30/minute")
async def read_terms(request: Request, token: str, db: AsyncSession = Depends(get_db)):
    return await _public_view(db, *await _by_token(db, token))


@router.get("/company-terms/public/{token}/pdf")
@limiter.limit("15/minute")
async def read_terms_as_pdf(request: Request, token: str, db: AsyncSession = Depends(get_db)):
    terms, company = await _by_token(db, token)
    return _pdf(company, terms, await terms_pdf.render(db, terms, company))


@router.post("/company-terms/public/{token}/sign", response_model=PublicTermsOut)
@limiter.limit("10/minute")
async def sign_terms(request: Request, token: str, payload: SignIn, db: AsyncSession = Depends(get_db)):
    from app.routers.contract.public import _decode_signature

    terms, company = await _by_token(db, token)
    _assert_can_sign(terms, company)
    if not payload.authorised:
        raise BadRequestError(
            title="Confirm You Can Sign", message=f"Tick the box to confirm you are allowed to sign for {company.name}.")
    image = _decode_signature(payload)
    tenant_id = terms.tenant_id
    try:
        url = await upload_file(
            file=UploadFile(filename=f"company_terms_{terms.id}_{int(service.now().timestamp())}.png", file=io.BytesIO(image),
                            headers={"content-type": "image/png"}),
            tenant_id=tenant_id, category="compliance")
    except AppException:
        raise
    except Exception:
        logger.exception("Signature upload failed for company terms %s", terms.id)
        raise ServerError(
            title="Signature Not Saved", message="We couldn't save your signature. Please try again in a moment.")

    # Locked only now: a slow upload never holds the company.
    terms, company = await _by_token(db, token, lock=True)
    _assert_can_sign(terms, company)
    doc = await rules.document(db, terms, company)
    if doc["hash"] != payload.wording_hash:
        raise ConflictError(
            title="The Terms Changed", message="The agency changed the terms while you were reading. Reload the page and read them again.")
    terms.status, terms.signed_at = "signed", service.now()
    terms.signer_name, terms.signer_title, terms.signature_url = payload.signer_name, payload.signer_title, url
    terms.clauses, terms.parties, terms.wording_hash = doc["clauses"], doc["parties"], doc["hash"]
    await service.log(db, company, None, "sign_company_terms", "Company Terms Signed",
                      version=terms.version, signed_by=payload.signer_name)
    tenant = await db.get(Tenant, tenant_id)
    if tenant and tenant.owner_id:
        try:
            async with db.begin_nested():
                await NotificationService.create(
                    db=db, tenant_id=tenant_id, user_ids=tenant.owner_id, type=NotificationType.contract,
                    priority=NotificationPriority.high, title="Company terms signed",
                    message=f"{payload.signer_name} signed your terms for {company.name}.",
                    action_url=f"/dashboard/clients/companies/{company.id}#terms",
                    payload={"company_id": company.id, "action_label": "View company"})
        except Exception:
            logger.exception("Notification for signed company terms %s failed", terms.id)
    await db.commit()
    await invalidate_booking_cache(tenant_id)
    return await _public_view(db, *await _by_token(db, token))


def _assert_can_sign(terms: CompanyTerms, company: Company) -> None:
    if terms.status == "signed":
        raise BadRequestError(title="Already Signed", message="These terms have been signed. You can download them on this page.")
    if company.is_archived or company.status != "approved":
        raise BadRequestError(
            title="Can't Sign Yet", message="The agency is still checking your company's details. Contact them for help.")
