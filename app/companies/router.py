"""Corporate clients, agency side (/companies). Staff add and edit; only agency admins decide."""
from fastapi import APIRouter, Depends, File, Request, UploadFile, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.companies import booking as trips, service
from app.companies.countries import DEFAULT_COUNTRY, rules_for
from app.companies.models import Company, CompanyDocument, CompanyMember
from app.companies.schemas import (
    ClientCompanyOut, CompanyAccountOut, CompanyCreate, CompanyListItem, CompanyOptions, CompanyOut, CompanyOwingOut,
    CompanyUpdate,
    DocumentOption, MemberEmail, MemberLink, MemberOut, ReasonIn, TypeOption,
)
from app.core.errors import AuthorizationError, BadRequestError
from app.core.limiter import limiter
from app.db.database import get_db
from app.dependencies.auth import get_current_user
from app.dependencies.subscription import require_active_subscription
from app.models.users import User, UserRole
from app.schemas.client_invite import ClientInviteCreate, ClientInviteOut
from app.services.cache import invalidate_client_cache
from app.services.document_security import assert_allowed_content_type
from app.services.invited_clients import create_invited_client
from app.services.storage import delete_file, upload_file

router = APIRouter(prefix="/companies", tags=["companies"])


def _agency(user: User) -> User:
    if user.tenant_id is None:
        raise AuthorizationError(message="Your account is not associated with a rental business.")
    return user


async def reader(user: User = Depends(get_current_user)) -> User:
    return _agency(user)


async def staff(user: User = Depends(require_active_subscription)) -> User:
    return _agency(user)


async def agency_admin(user: User = Depends(staff)) -> User:
    if user.role != UserRole.tenant_admin:
        raise AuthorizationError(message="Only an agency admin can do this.")
    return user


class InviteIn(ClientInviteCreate, MemberEmail):
    """A new staff driver: their own link, already tied to the company."""


# ─── Reading ────────────────────────────────────────────────────────────────

@router.get("/options", response_model=CompanyOptions)
async def options(_: User = Depends(reader)):
    """Company types and what each must send (Kenya for now)."""
    rules = rules_for(DEFAULT_COUNTRY)
    return CompanyOptions(
        country=DEFAULT_COUNTRY, tax_id_label=rules.tax_id_label, tax_id_hint=rules.tax_id_hint,
        registration_label=rules.registration_label,
        types=[TypeOption(
            value=value, label=t.label, needs_registration_number=t.needs_registration_number,
            documents=[DocumentOption(kind=d, label=rules.documents[d]) for d in t.documents],
        ) for value, t in rules.types.items()],
    )


@router.get("/", response_model=list[CompanyListItem])
async def list_companies(archived: bool = False, db: AsyncSession = Depends(get_db), user: User = Depends(reader)):
    return await service.list_companies(db, user.tenant_id, archived=archived)


@router.get("/by-client/{client_id}", response_model=ClientCompanyOut | None)
async def company_of_client(client_id: int, db: AsyncSession = Depends(get_db), user: User = Depends(reader)):
    found = await service.current_link(db, user.tenant_id, client_id)
    if not found:
        return None
    member, company = found
    return ClientCompanyOut(company_id=company.id, name=company.name, status=company.status, work_email=member.work_email)


@router.get("/money/owing", response_model=list[CompanyOwingOut])
async def companies_owing(db: AsyncSession = Depends(get_db), user: User = Depends(staff)):
    return await trips.owing(db, user.tenant_id)


@router.get("/{company_id}", response_model=CompanyOut)
async def get_company(company_id: int, db: AsyncSession = Depends(get_db), user: User = Depends(reader)):
    return await service.detail(db, user.tenant_id, company_id)


@router.get("/{company_id}/account", response_model=CompanyAccountOut)
async def company_account(company_id: int, db: AsyncSession = Depends(get_db), user: User = Depends(staff)):
    """The trips this company pays for and its money. Never its staff's private trips."""
    return await trips.account(db, user.tenant_id, company_id)


@router.get("/{company_id}/members", response_model=list[MemberOut])
async def list_members(company_id: int, db: AsyncSession = Depends(get_db), user: User = Depends(reader)):
    await service.load(db, user.tenant_id, company_id)
    return await service.members(db, user.tenant_id, company_id)


# ─── Adding and editing ─────────────────────────────────────────────────────

@router.post("/", response_model=CompanyOut, status_code=status.HTTP_201_CREATED)
@limiter.limit("30/minute")
async def create_company(
    request: Request, payload: CompanyCreate, db: AsyncSession = Depends(get_db), user: User = Depends(staff),
):
    company = Company(
        tenant_id=user.tenant_id, country=DEFAULT_COUNTRY, name=payload.name, status="pending",
        contacts=[], documents=[], created_by=user.id)
    db.add(company)
    await service.save(db, company, payload, is_new=True)
    await service.log(db, company, user.id, "create_company", "New Company Added")
    await db.commit()
    return await service.detail(db, user.tenant_id, company.id)


@router.patch("/{company_id}", response_model=CompanyOut)
@limiter.limit("60/minute")
async def update_company(
    request: Request, company_id: int, payload: CompanyUpdate,
    db: AsyncSession = Depends(get_db), user: User = Depends(staff),
):
    company = await service.load(db, user.tenant_id, company_id, lock=True)
    service.assert_open(company)
    await service.save(db, company, payload)
    await db.commit()
    return await service.detail(db, user.tenant_id, company_id)


# ─── Documents ──────────────────────────────────────────────────────────────

def _delete_quietly(url: str | None, tenant_id: int) -> None:
    """A leftover file is better than an error after the change was saved."""
    if url:
        try:
            delete_file(url, tenant_id=tenant_id)
        except Exception:
            pass


@router.post("/{company_id}/documents/{kind}", response_model=CompanyOut)
@limiter.limit("30/minute")
async def upload_document(
    request: Request, company_id: int, kind: str, file: UploadFile = File(...),
    db: AsyncSession = Depends(get_db), user: User = Depends(staff),
):
    company = await service.load(db, user.tenant_id, company_id)
    service.assert_open(company)
    if kind not in rules_for(company.country).documents:
        raise BadRequestError(title="Unknown Document", message="Choose a document from the list.")
    assert_allowed_content_type(file.content_type, allow_pdf=True)
    url = await upload_file(file=file, tenant_id=user.tenant_id, category="compliance")
    try:
        # Locked only now: a slow upload never holds the company.
        company = await service.load(db, user.tenant_id, company_id, lock=True)
        service.assert_open(company)
        old = next((d for d in company.documents if d.kind == kind), None)
        old_url = old.url if old else None
        if old:
            company.documents.remove(old)
            await db.flush()
        company.documents.append(CompanyDocument(
            tenant_id=user.tenant_id, kind=kind, url=url, file_name=(file.filename or "")[-255:] or None,
            content_type=file.content_type, created_by=user.id))
        # Replacing a checked document undoes the approval; adding a missing one doesn't.
        service.recheck(company, checked_changed=old is not None)
        await db.commit()
    except Exception:
        _delete_quietly(url, user.tenant_id)
        raise
    _delete_quietly(old_url, user.tenant_id)
    return await service.detail(db, user.tenant_id, company_id)


@router.delete("/{company_id}/documents/{kind}", response_model=CompanyOut)
@limiter.limit("30/minute")
async def delete_document(
    request: Request, company_id: int, kind: str, db: AsyncSession = Depends(get_db), user: User = Depends(staff),
):
    company = await service.load(db, user.tenant_id, company_id, lock=True)
    service.assert_open(company)
    doc = next((d for d in company.documents if d.kind == kind), None)
    url = doc.url if doc else None
    if doc:
        company.documents.remove(doc)
        service.recheck(company, checked_changed=True)
        await db.commit()
        _delete_quietly(url, user.tenant_id)
    return await service.detail(db, user.tenant_id, company_id)


# ─── Decisions (agency admins) ──────────────────────────────────────────────

@router.post("/{company_id}/approve", response_model=CompanyOut)
@limiter.limit("30/minute")
async def approve(
    request: Request, company_id: int, db: AsyncSession = Depends(get_db), user: User = Depends(agency_admin),
):
    company = await service.load(db, user.tenant_id, company_id, lock=True)
    service.assert_open(company)
    if company.status == "suspended":
        raise BadRequestError(title="Company Suspended", message="Reactivate this company instead.")
    need = service.missing(company)
    if need:
        raise BadRequestError(
            title="Not Ready Yet", message="Still needed: " + ", ".join(m.label for m in need) + ".")
    company.status, company.status_reason = "approved", None
    company.approved_at, company.approved_by = service.now(), user.id
    await service.log(db, company, user.id, "approve_company", "Company Approved")
    await db.commit()
    return await service.detail(db, user.tenant_id, company_id)


@router.post("/{company_id}/reject", response_model=CompanyOut)
@limiter.limit("30/minute")
async def reject(
    request: Request, company_id: int, payload: ReasonIn,
    db: AsyncSession = Depends(get_db), user: User = Depends(agency_admin),
):
    company = await service.load(db, user.tenant_id, company_id, lock=True)
    service.assert_open(company)
    if company.status != "pending":
        raise BadRequestError(title="Not Waiting for a Check", message="Only a pending company can be rejected.")
    company.status, company.status_reason = "rejected", payload.reason
    company.approved_at = company.approved_by = None
    await service.log(db, company, user.id, "reject_company", "Company Rejected", reason=payload.reason)
    await db.commit()
    return await service.detail(db, user.tenant_id, company_id)


@router.post("/{company_id}/suspend", response_model=CompanyOut)
@limiter.limit("30/minute")
async def suspend(
    request: Request, company_id: int, payload: ReasonIn,
    db: AsyncSession = Depends(get_db), user: User = Depends(agency_admin),
):
    company = await service.load(db, user.tenant_id, company_id, lock=True)
    service.assert_open(company)
    company.status, company.status_reason = "suspended", payload.reason
    await service.log(db, company, user.id, "suspend_company", "Company Suspended", reason=payload.reason)
    await db.commit()
    return await service.detail(db, user.tenant_id, company_id)


@router.post("/{company_id}/reactivate", response_model=CompanyOut)
@limiter.limit("30/minute")
async def reactivate(
    request: Request, company_id: int, db: AsyncSession = Depends(get_db), user: User = Depends(agency_admin),
):
    """Back to approved when its approval still stands, otherwise to pending."""
    company = await service.load(db, user.tenant_id, company_id, lock=True)
    service.assert_open(company)
    if company.status != "suspended":
        raise BadRequestError(title="Not Suspended", message="This company isn't suspended.")
    stands = company.approved_at is not None and not service.missing(company)
    company.status, company.status_reason = ("approved" if stands else "pending"), None
    await service.log(db, company, user.id, "reactivate_company", "Company Reactivated")
    await db.commit()
    return await service.detail(db, user.tenant_id, company_id)


@router.post("/{company_id}/allow-free-email", response_model=CompanyOut)
@limiter.limit("30/minute")
async def allow_free_email(
    request: Request, company_id: int, payload: ReasonIn,
    db: AsyncSession = Depends(get_db), user: User = Depends(agency_admin),
):
    """Accept a Gmail or other free address, after the documents are in."""
    company = await service.load(db, user.tenant_id, company_id, lock=True)
    service.assert_open(company)
    free = service.free_emails(company)
    if not free:
        raise BadRequestError(title="Nothing to Allow", message="This company doesn't use a free email address.")
    if company.company_type is None or any(m.section == "documents" for m in service.missing(company)):
        raise BadRequestError(
            title="Check the Documents First",
            message="Choose the company type and upload its documents before allowing a free email address.")
    company.free_email_reason = payload.reason
    company.free_email_allowed_at, company.free_email_allowed_by = service.now(), user.id
    await service.log(
        db, company, user.id, "allow_company_free_email", "Free Email Allowed", emails=", ".join(free), reason=payload.reason)
    await db.commit()
    return await service.detail(db, user.tenant_id, company_id)


@router.post("/{company_id}/archive", response_model=CompanyOut)
@limiter.limit("30/minute")
async def archive(
    request: Request, company_id: int, db: AsyncSession = Depends(get_db), user: User = Depends(agency_admin),
):
    company = await service.load(db, user.tenant_id, company_id, lock=True)
    if not company.is_archived:
        await trips.assert_no_live_trips(db, company)
        company.is_archived, company.archived_at = True, service.now()
        await service.log(db, company, user.id, "archive_company", "Company Archived")
        await db.commit()
    return await service.detail(db, user.tenant_id, company_id)


@router.post("/{company_id}/restore", response_model=CompanyOut)
@limiter.limit("30/minute")
async def restore(
    request: Request, company_id: int, db: AsyncSession = Depends(get_db), user: User = Depends(agency_admin),
):
    company = await service.load(db, user.tenant_id, company_id, lock=True)
    if company.is_archived:
        company.is_archived, company.archived_at = False, None
        await service.log(db, company, user.id, "restore_company", "Company Restored")
        await db.commit()
    return await service.detail(db, user.tenant_id, company_id)


# ─── Staff drivers ──────────────────────────────────────────────────────────

@router.post("/{company_id}/members", response_model=list[MemberOut], status_code=status.HTTP_201_CREATED)
@limiter.limit("60/minute")
async def link_member(
    request: Request, company_id: int, payload: MemberLink,
    db: AsyncSession = Depends(get_db), user: User = Depends(staff),
):
    company = await service.load(db, user.tenant_id, company_id, lock=True)
    await service.link(db, company, payload.client_id, payload.work_email, user.id)
    await db.commit()
    return await service.members(db, user.tenant_id, company_id)


@router.post("/{company_id}/members/invite", response_model=ClientInviteOut, status_code=status.HTTP_201_CREATED)
@limiter.limit("20/minute")
async def invite_member(
    request: Request, company_id: int, payload: InviteIn,
    db: AsyncSession = Depends(get_db), user: User = Depends(staff),
):
    """Someone new: an Invited client linked to the company, and their own one-time link."""
    company = await service.load(db, user.tenant_id, company_id, lock=True)
    service.assert_takes_staff(company)
    service.assert_work_email(company, payload.work_email)
    invite = await create_invited_client(db, user.tenant_id, payload)
    db.add(CompanyMember(
        tenant_id=user.tenant_id, company_id=company.id, client_id=invite.client_id,
        work_email=payload.work_email, created_by=user.id))
    await service.flush_or_conflict(db)
    await db.commit()
    await invalidate_client_cache(user.tenant_id)
    await db.refresh(invite)
    return invite


@router.patch("/{company_id}/members/{member_id}", response_model=list[MemberOut])
@limiter.limit("60/minute")
async def change_work_email(
    request: Request, company_id: int, member_id: int, payload: MemberEmail,
    db: AsyncSession = Depends(get_db), user: User = Depends(staff),
):
    company = await service.load(db, user.tenant_id, company_id)
    service.assert_open(company)
    service.assert_work_email(company, payload.work_email)
    member = await service.member_of(db, company, member_id)
    member.work_email = payload.work_email
    await db.commit()
    return await service.members(db, user.tenant_id, company_id)


@router.delete("/{company_id}/members/{member_id}", response_model=list[MemberOut])
@limiter.limit("60/minute")
async def remove_member(
    request: Request, company_id: int, member_id: int,
    db: AsyncSession = Depends(get_db), user: User = Depends(staff),
):
    """They stop driving for the company and stay an ordinary client. The link is kept as history."""
    company = await service.load(db, user.tenant_id, company_id)
    member = await service.member_of(db, company, member_id)
    member.left_at, member.removed_by = service.now(), user.id
    await db.commit()
    return await service.members(db, user.tenant_id, company_id)
