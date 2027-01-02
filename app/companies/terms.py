"""Company terms: signed once by the company's signatory, by link, before its first trip
(corporate clients, step 2 part B; user decisions 2027-01-02).

  - The wording is the agency's own: Settings, Business Policies, Company Terms.
  - Until it is signed, a link shows the live wording. Signing freezes the wording and both
    parties' details, so a signed version always reads as it was signed.
  - When the agency changes its wording, the company is asked to sign a new version. What it
    signed before stays in force until then, so an edit never stops the trips already booked.
  - A signature belongs to one legal company: if its KRA PIN or registration number changes,
    the signed terms no longer cover it.
  - A trip a company pays for can't start until its terms are signed, unless an agency admin
    allows that one trip, with a reason.
"""
from __future__ import annotations

import hashlib
import json
import uuid
from datetime import datetime, timedelta
from typing import Any, Iterable, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.companies import service
from app.companies.models import Company, CompanyTerms
from app.core.brand import app_url
from app.core.errors import BadRequestError, NotFoundError
from app.models.bookings import Booking, BookingStatus
from app.models.tenant_policies import PolicyCategory
from app.models.tenant_profile import TenantProfile
from app.models.tenants import Tenant
from app.services.business_policy import get_effective_policy_document

LINK_DAYS = 30
CATEGORY = PolicyCategory.company_terms


# ─── The wording ────────────────────────────────────────────────────────────

async def wording(db: AsyncSession, tenant_id: int) -> list[dict]:
    """The agency's company terms as they are now."""
    document = await get_effective_policy_document(db, tenant_id, (CATEGORY,))
    return [{"title": c["title"], "content": c["content"]} for c in document[CATEGORY.value]]


def fingerprint(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


# ─── What is signed, and whether it still counts ────────────────────────────

def _legal(details: Any) -> tuple:
    get = details.get if isinstance(details, dict) else lambda f: getattr(details, f, None)
    return get("tax_id") or None, get("registration_number") or None


def covers(terms: Optional[CompanyTerms], company: Company) -> bool:
    return bool(terms and terms.status == "signed" and _legal(terms.parties["company"]) == _legal(company))


def newest_signed(rows: Iterable[CompanyTerms]) -> Optional[CompanyTerms]:
    return max((t for t in rows if t.status == "signed"), key=lambda t: t.version, default=None)


async def versions(db: AsyncSession, company: Company) -> list[CompanyTerms]:
    """Newest first."""
    return list((await db.execute(
        select(CompanyTerms)
        .where(CompanyTerms.company_id == company.id, CompanyTerms.tenant_id == company.tenant_id)
        .order_by(CompanyTerms.version.desc())
    )).scalars().all())


async def in_force(db: AsyncSession, company: Optional[Company]) -> Optional[CompanyTerms]:
    """The signed terms this company is bound by, or None."""
    if company is None:
        return None
    signed = newest_signed(await versions(db, company))
    return signed if covers(signed, company) else None


async def signed_companies(db: AsyncSession, companies: list[Company]) -> set[int]:
    """Which of these are covered by signed terms (one query, for lists)."""
    if not companies:
        return set()
    rows = (await db.execute(select(CompanyTerms).where(
        CompanyTerms.company_id.in_([c.id for c in companies]), CompanyTerms.status == "signed"))).scalars().all()
    by_company: dict[int, list[CompanyTerms]] = {}
    for t in rows:
        by_company.setdefault(t.company_id, []).append(t)
    return {c.id for c in companies if covers(newest_signed(by_company.get(c.id, ())), c)}


def state(signed: Optional[CompanyTerms], company: Company, live_hash: str) -> str:
    """unsigned | signed | changed (signed, and a newer wording waits) | details (signed as another legal company)."""
    if signed is None:
        return "unsigned"
    if not covers(signed, company):
        return "details"
    return "signed" if signed.wording_hash == live_hash else "changed"


# ─── The link ───────────────────────────────────────────────────────────────

def link(terms: CompanyTerms) -> Optional[str]:
    return app_url(f"/company-terms/{terms.share_token}") if terms.share_token else None


def link_open(terms: CompanyTerms, now: Optional[datetime] = None) -> bool:
    return bool(terms.share_token) and (
        terms.share_token_expires_at is None or terms.share_token_expires_at > (now or service.now()))


def _renew(terms: CompanyTerms) -> None:
    """Keep the link they already have while it works; always give it 30 more days."""
    if not link_open(terms):
        terms.share_token = str(uuid.uuid4())
    terms.share_token_expires_at = service.now() + timedelta(days=LINK_DAYS)


async def send(db: AsyncSession, company: Company, user_id: int) -> CompanyTerms:
    """A link to sign, on the version that is waiting or on a new one. The company must be
    locked by the caller. Flushes; the caller commits."""
    service.assert_open(company)
    if company.status != "approved":
        raise BadRequestError(
            title="Approve the Company First",
            message=f"{company.name} can sign your terms once an agency admin has approved it.")
    rows = await versions(db, company)
    waiting = next((t for t in rows if t.status == "sent"), None)
    if waiting is None:
        signed = newest_signed(rows)
        if state(signed, company, fingerprint(await wording(db, company.tenant_id))) == "signed":
            raise BadRequestError(
                title="Already Signed", message=f"{company.name} has signed your latest terms. There is nothing new to sign.")
        waiting = CompanyTerms(tenant_id=company.tenant_id, company_id=company.id, status="sent",
                               version=(rows[0].version if rows else 0) + 1, created_by=user_id)
        db.add(waiting)
        await service.log(db, company, user_id, "send_company_terms", "Company Terms Sent", version=waiting.version)
    _renew(waiting)
    await db.flush()
    return waiting


# ─── What a version says ────────────────────────────────────────────────────

def signatory(company: Company):
    """Who should sign: the named signatory, else the company's admin."""
    return service.contact(company, "signatory") or service.contact(company, "admin")


async def _agency(db: AsyncSession, tenant_id: int) -> dict:
    tenant = await db.get(Tenant, tenant_id)
    p = (await db.execute(select(TenantProfile).where(TenantProfile.tenant_id == tenant_id))).scalars().first()
    return {
        "name": (getattr(tenant, "name", None) or getattr(p, "company_name", None) or "").upper(),
        "pin": getattr(p, "tax_number", None), "address": getattr(p, "address", None),
        "phone": getattr(p, "phone", None), "email": getattr(p, "email", None),
        "logo": getattr(p, "logo_url", None), "signature": getattr(p, "company_signature_path", None),
    }


async def document(db: AsyncSession, terms: CompanyTerms, company: Company) -> dict:
    """The clauses and the parties: as signed, else as they are now."""
    if terms.status == "signed":
        return {"clauses": terms.clauses, "parties": terms.parties, "hash": terms.wording_hash}
    clauses = await wording(db, terms.tenant_id)
    return {
        "clauses": clauses,
        "hash": fingerprint(clauses),
        "parties": {
            "agency": await _agency(db, terms.tenant_id),
            "company": {f: getattr(company, f) for f in ("name", "tax_id", "registration_number", "address", "phone", "email")},
        },
    }


async def one(db: AsyncSession, company: Company, terms_id: int) -> CompanyTerms:
    terms = next((t for t in await versions(db, company) if t.id == terms_id), None)
    if terms is None:
        raise NotFoundError(title="Terms Not Found", message="We couldn't find this version of the company's terms.")
    return terms


# ─── Starting a trip ────────────────────────────────────────────────────────

async def blocks_start(db: AsyncSession, booking: Booking) -> bool:
    """A company pays, it hasn't signed the terms, and no admin has allowed this trip."""
    if booking.company_id is None or booking.company_terms_waived_at is not None:
        return False
    return await in_force(db, await service.load(db, booking.tenant_id, booking.company_id)) is None


async def allow_trip(db: AsyncSession, tenant_id: int, booking_id: int, user_id: int, reason: str) -> Booking:
    """An agency admin lets this one trip start without signed terms. Flushes; the caller commits."""
    booking = (await db.execute(
        select(Booking).where(Booking.id == booking_id, Booking.tenant_id == tenant_id).with_for_update()
    )).scalars().first()
    if booking is None:
        raise NotFoundError(title="Booking Not Found", message="We couldn't find this booking.")
    if booking.status not in (BookingStatus.pending, BookingStatus.confirmed):
        raise BadRequestError(title="Too Late to Allow", message="Only a trip that hasn't started yet can be allowed.")
    if not await blocks_start(db, booking):
        raise BadRequestError(title="Nothing to Allow", message="The company's terms don't stop this trip.")
    booking.company_terms_waived_at = service.now()
    booking.company_terms_waived_by = user_id
    booking.company_terms_waived_reason = reason
    company = await service.load(db, tenant_id, booking.company_id)
    await service.log(db, company, user_id, "allow_trip_without_terms", "Trip Allowed Without Signed Terms",
                      booking_number=booking.booking_number, reason=reason)
    await db.flush()
    return booking


# ─── The hirer on a trip's contract ─────────────────────────────────────────

def _hire_words(company: str, person: str, agency: str, drives: bool, terms: Optional[dict]) -> list[str]:
    role = "driver" if drives else "passenger"
    duty = (f"The driver, {person}, answers for driving safely and within the law, for the declarations in this "
            "agreement and for checking the vehicle at handover." if drives else
            f"The passenger, {person}, signs to confirm the trip and the vehicle.")
    return [
        f"{company} is the hirer of this vehicle. {person} travels for the company and signs this agreement as its "
        f"{role}, not as the hirer.",
        "The company pays for the hire. It answers for damage, loss and theft, the insurance excess, traffic fines, "
        "parking and tolls during the hire.",
        duty,
        f"Where this agreement says \"renter\", \"client\", \"lessee\", \"you\" or \"I\" about payment, costs or damage, it means "
        f"{company}. Where it is about driving, it means whoever drives the vehicle.",
        (f"{company} signed {agency}'s company terms, version {terms['version']}, on {terms['signed_on']}. "
         "They apply to this trip.") if terms else
        f"{company} had not signed {agency}'s company terms when this agreement was made.",
    ]


async def hirer(db: AsyncSession, booking: Booking, person: Optional[str]) -> Optional[dict]:
    """The company as the hirer on the trip's contract (plain values: frozen when it is signed)."""
    if booking.company_id is None:
        return None
    from app.services.invoice_pdf import day

    company = await service.load(db, booking.tenant_id, booking.company_id)
    signed = await in_force(db, company)
    terms = {"version": signed.version, "signed_on": day(signed.signed_at), "signed_by": signed.signer_name} if signed else None
    drives = (booking.service_type or "selfdrive") == "selfdrive"
    agency = await db.get(Tenant, booking.tenant_id)
    return {
        "name": company.name, "tax_id": company.tax_id, "registration_number": company.registration_number,
        "address": company.address, "order_number": booking.company_order_number,
        "approved_by": booking.company_approved_by, "person_role": "driver" if drives else "passenger", "terms": terms,
        "words": _hire_words(company.name, person or "the traveller", (agency.name if agency else "the owner").upper(), drives, terms),
    }
