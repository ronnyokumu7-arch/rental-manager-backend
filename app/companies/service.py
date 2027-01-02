"""The rules for corporate clients: what is missing, who may be linked, when approval lapses."""
from datetime import datetime, timezone

from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.companies.countries import rules_for
from app.companies.free_email import is_free_email
from app.companies.models import CONTACT_ROLES, Company, CompanyContact, CompanyDocument, CompanyMember
from app.companies.schemas import (
    CompanyListItem, CompanyOut, CompanyUpdate, ContactIn, ContactOut, DocumentOut, MemberOut, MissingItem,
)
from app.core.errors import BadRequestError, ConflictError, NotFoundError, ValidationFailedError
from app.models.clients import Client
from app.services.activity_log import ActivityLogService

# Changing one of these means the documents must be checked again.
CHECKED_FIELDS = {"name", "company_type", "registration_number", "tax_id"}


def now() -> datetime:
    return datetime.now(timezone.utc)


# ─── Reading ────────────────────────────────────────────────────────────────

async def load(db: AsyncSession, tenant_id: int, company_id: int, *, lock: bool = False) -> Company:
    stmt = (
        select(Company)
        .where(Company.id == company_id, Company.tenant_id == tenant_id)
        .execution_options(populate_existing=True)
    )
    if lock:
        stmt = stmt.with_for_update()
    company = (await db.execute(stmt)).scalars().first()
    if company is None:
        raise NotFoundError(
            title="Company Not Found",
            message="We couldn't find this company. It may belong to another agency.",
        )
    return company


def contact(company: Company, role: str) -> CompanyContact | None:
    return next((c for c in company.contacts if c.role == role), None)


def free_emails(company: Company) -> list[str]:
    found = [company.email] + [c.email for role in CONTACT_ROLES if (c := contact(company, role))]
    return sorted({e for e in found if is_free_email(e)})


def missing(company: Company) -> list[MissingItem]:
    """Everything still needed before an admin can approve the company."""
    rules = rules_for(company.country)
    kind = rules.types.get(company.company_type or "")
    need: list[MissingItem] = []

    def add(key, section, label):
        need.append(MissingItem(key=key, section=section, label=label))

    if kind is None:
        add("company_type", "details", "Company type")
    if not company.registration_number and (kind is None or kind.needs_registration_number):
        add("registration_number", "details", rules.registration_label)
    if not company.tax_id:
        add("tax_id", "details", rules.tax_id_label)
    for field, label in (("address", "Address"), ("phone", "Company phone"), ("email", "Company email")):
        if not getattr(company, field):
            add(field, "details", label)
    admin = contact(company, "admin")
    if admin is None:
        add("admin", "contacts", "Company admin")
    else:
        if not admin.phone:
            add("admin_phone", "contacts", "Company admin's phone")
        if not admin.email:
            add("admin_email", "contacts", "Company admin's email")
    on_file = {d.kind for d in company.documents}
    for doc in kind.documents if kind else ():
        if doc not in on_file:
            add(doc, "documents", rules.documents[doc])
    if free_emails(company) and company.free_email_allowed_at is None:
        add("free_email", "email", "A company email address (not Gmail or another free one)")
    return need


def _contact_out(company: Company, role: str) -> ContactOut | None:
    c = contact(company, role)
    return ContactOut.model_construct(full_name=c.full_name, job_title=c.job_title, phone=c.phone, email=c.email) if c else None


def _list_fields(company: Company, staff_count: int, terms_signed: bool) -> dict:
    kind = rules_for(company.country).types.get(company.company_type or "")
    return dict(
        id=company.id, name=company.name, trading_name=company.trading_name, company_type=company.company_type,
        type_label=kind.label if kind else None, tax_id=company.tax_id,
        registration_number=company.registration_number, phone=company.phone, email=company.email,
        status=company.status, status_reason=company.status_reason, is_archived=company.is_archived,
        admin=_contact_out(company, "admin"), staff_count=staff_count, missing_count=len(missing(company)),
        terms_signed=terms_signed,
        created_at=company.created_at,
    )


def _documents(company: Company) -> list[DocumentOut]:
    """The documents its type needs (sent or not), then any others on file."""
    rules = rules_for(company.country)
    kind = rules.types.get(company.company_type or "")
    required = list(kind.documents) if kind else []
    on_file = {d.kind: d for d in company.documents}
    out = []
    for key in required + sorted(k for k in on_file if k not in required):
        d = on_file.get(key)
        out.append(DocumentOut(
            kind=key, label=rules.documents.get(key, "Document"), required=key in required,
            url=d.url if d else None, file_name=d.file_name if d else None,
            content_type=d.content_type if d else None, uploaded_at=d.created_at if d else None,
        ))
    return out


async def _staff_counts(db: AsyncSession, tenant_id: int, company_id: int | None = None) -> dict[int, int]:
    stmt = (
        select(CompanyMember.company_id, func.count())
        .where(CompanyMember.tenant_id == tenant_id, CompanyMember.left_at.is_(None))
        .group_by(CompanyMember.company_id)
    )
    if company_id is not None:
        stmt = stmt.where(CompanyMember.company_id == company_id)
    return dict((await db.execute(stmt)).all())


async def list_companies(db: AsyncSession, tenant_id: int, *, archived: bool) -> list[CompanyListItem]:
    rows = (await db.execute(
        select(Company)
        .where(Company.tenant_id == tenant_id, Company.is_archived.is_(archived))
        .order_by(func.lower(Company.name), Company.id)
    )).scalars().all()
    from app.companies import terms

    counts, signed = await _staff_counts(db, tenant_id), await terms.signed_companies(db, rows)
    return [CompanyListItem(**_list_fields(c, counts.get(c.id, 0), c.id in signed)) for c in rows]


async def detail(db: AsyncSession, tenant_id: int, company_id: int) -> CompanyOut:
    from app.companies import terms

    c = await load(db, tenant_id, company_id)
    counts = await _staff_counts(db, tenant_id, company_id)
    return CompanyOut(
        **_list_fields(c, counts.get(c.id, 0), await terms.in_force(db, c) is not None),
        country=c.country, address=c.address, website=c.website, notes=c.notes,
        finance=_contact_out(c, "finance"), signatory=_contact_out(c, "signatory"),
        documents=_documents(c), missing=missing(c), free_emails=free_emails(c),
        free_email_allowed=c.free_email_allowed_at is not None, free_email_reason=c.free_email_reason,
        approved_at=c.approved_at,
    )


# ─── Saving ─────────────────────────────────────────────────────────────────

async def _assert_not_on_file(db: AsyncSession, tenant_id: int, values: dict, exclude_id: int | None) -> None:
    """The same PIN or registration number can't be added twice in one agency."""
    rules = rules_for(None)
    for field, label in (("tax_id", rules.tax_id_label), ("registration_number", rules.registration_label.lower())):
        value = "".join((values.get(field) or "").split()).upper()
        if not value:
            continue
        stmt = select(Company).where(Company.tenant_id == tenant_id, getattr(Company, field) == value)
        if exclude_id is not None:
            stmt = stmt.where(Company.id != exclude_id)
        other = (await db.execute(stmt)).scalars().first()
        if other:
            where = "in your archived companies" if other.is_archived else "on file"
            raise ConflictError(
                title="Company Already on File",
                message=f"{other.name} is already {where} with this {label}.",
                field_errors={field: f"Already used by {other.name}"},
            )


def _set_contact(company: Company, role: str, value: dict | None) -> None:
    current = contact(company, role)
    if value is None:
        if current:
            company.contacts.remove(current)
        return
    data = ContactIn(**value).model_dump()
    data["job_title"] = data["job_title"] or None
    if current is None:
        company.contacts.append(CompanyContact(tenant_id=company.tenant_id, role=role, **data))
    else:
        for field, v in data.items():
            setattr(current, field, v)


def recheck(company: Company, *, checked_changed: bool) -> None:
    """After any change. An approval stands for what was checked: when that changes, or
    something required goes missing, the company waits for an admin again."""
    if checked_changed or missing(company):
        was_approved = company.approved_at is not None
        company.approved_at = company.approved_by = None
        if company.status == "approved":
            company.status = "pending"
        if was_approved and company.status == "pending":
            company.status_reason = "Details changed after approval. Check the company again."
    if company.status == "rejected":
        company.status = "pending"  # the reason stays, so the reviewer sees what was wrong


async def save(db: AsyncSession, company: Company, payload: CompanyUpdate, *, is_new: bool = False) -> None:
    """Put the sent fields on the company. Flushes; the caller commits."""
    values = payload.model_dump(exclude_unset=True)
    contacts = {role: values.pop(role) for role in CONTACT_ROLES if role in values}
    if "name" in values and not values["name"]:
        raise ValidationFailedError(
            title="Name Needed", message="Enter the company's registered name.", field_errors={"name": "Enter a name"})
    await _assert_not_on_file(db, company.tenant_id, values, company.id)

    free_before = set() if is_new else set(free_emails(company))
    before = {f: getattr(company, f) for f in CHECKED_FIELDS}
    for field, value in values.items():
        setattr(company, field, value or None)
    for role, value in contacts.items():
        _set_contact(company, role, value)

    if not is_new:
        # An admin allowed the addresses they saw, not any later one.
        if set(free_emails(company)) - free_before:
            company.free_email_allowed_at = company.free_email_allowed_by = company.free_email_reason = None
        recheck(company, checked_changed=any(getattr(company, f) != v for f, v in before.items()))
    await flush_or_conflict(db)


async def flush_or_conflict(db: AsyncSession) -> None:
    """Two people saving the same thing at once: the second one is told, not shown an error page."""
    try:
        await db.flush()
    except IntegrityError as e:
        await db.rollback()
        if "uq_company_members_current" in str(e.orig):
            raise ConflictError(title="Already Linked", message="This person was just linked to a company.")
        raise ConflictError(
            title="Company Already on File",
            message="A company with this KRA PIN or registration number was just added.",
        )


def assert_open(company: Company) -> None:
    if company.is_archived:
        raise BadRequestError(title="Company Archived", message="Restore this company before changing it.")


# ─── Staff drivers ──────────────────────────────────────────────────────────

def assert_takes_staff(company: Company) -> None:
    assert_open(company)
    if company.status in ("suspended", "rejected"):
        raise BadRequestError(
            title="Can't Add Staff", message=f"This company is {company.status}. Sort that out first.")


def assert_work_email(company: Company, email: str | None) -> None:
    if is_free_email(email) and company.free_email_allowed_at is None:
        raise ValidationFailedError(
            title="Use a Work Email",
            message="Use their address at the company, not Gmail or another free one. You can also leave it empty.",
            field_errors={"work_email": "Use a company address, or leave it empty"},
        )


async def current_link(db: AsyncSession, tenant_id: int, client_id: int) -> tuple[CompanyMember, Company] | None:
    row = (await db.execute(
        select(CompanyMember, Company).join(Company, Company.id == CompanyMember.company_id).where(
            CompanyMember.client_id == client_id, CompanyMember.tenant_id == tenant_id,
            CompanyMember.left_at.is_(None),
        )
    )).first()
    return (row[0], row[1]) if row else None


async def link(db: AsyncSession, company: Company, client_id: int, work_email: str | None, user_id: int) -> CompanyMember:
    """Link a client already on file. Flushes; the caller commits."""
    assert_takes_staff(company)
    assert_work_email(company, work_email)
    client = (await db.execute(
        select(Client).where(Client.id == client_id, Client.tenant_id == company.tenant_id)
    )).scalars().first()
    if client is None or client.is_archived:
        raise NotFoundError(title="Client Not Found", message="We couldn't find this client, or they are archived.")
    existing = await current_link(db, company.tenant_id, client_id)
    if existing:
        raise ConflictError(
            title="Already Linked",
            message=f"{client.full_name} already drives for {existing[1].name}."
            + ("" if existing[1].id == company.id else " Remove them there first."),
        )
    member = CompanyMember(
        tenant_id=company.tenant_id, company_id=company.id, client_id=client.id, work_email=work_email, created_by=user_id)
    db.add(member)
    await flush_or_conflict(db)
    return member


async def member_of(db: AsyncSession, company: Company, member_id: int) -> CompanyMember:
    member = (await db.execute(
        select(CompanyMember).where(
            CompanyMember.id == member_id, CompanyMember.company_id == company.id,
            CompanyMember.tenant_id == company.tenant_id, CompanyMember.left_at.is_(None),
        ).with_for_update()
    )).scalars().first()
    if member is None:
        raise NotFoundError(title="Not Linked", message="This person no longer drives for this company.")
    return member


async def members(db: AsyncSession, tenant_id: int, company_id: int) -> list[MemberOut]:
    """Current staff first, then those who left."""
    rows = (await db.execute(
        select(CompanyMember, Client).join(Client, Client.id == CompanyMember.client_id)
        .where(CompanyMember.company_id == company_id, CompanyMember.tenant_id == tenant_id)
        .order_by(CompanyMember.left_at.isnot(None), CompanyMember.left_at.desc(), func.lower(Client.full_name))
    )).all()
    return [
        MemberOut(
            id=m.id, client_id=c.id, full_name=c.full_name, phone=c.phone, work_email=m.work_email,
            joined_at=m.created_at, left_at=m.left_at,
            client_status=getattr(c.status, "value", c.status), verification_status=c.verification_status,
            is_invited=c.is_invited, invite_expires_at=c.invite_expires_at, dl_expiry=c.dl_expiry,
            client_archived=c.is_archived,
        ) for m, c in rows
    ]


async def log(db: AsyncSession, company: Company, user_id: int, action: str, label: str, **details) -> None:
    await ActivityLogService.log(
        db=db, tenant_id=company.tenant_id, user_id=user_id, action=action, label=label,
        target_type="company", target_id=company.id, summary={"company_name": company.name, **details},
        details={"company_name": company.name, **details},
    )
