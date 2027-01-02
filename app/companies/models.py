"""Corporate client tables. A company is its own record, never a row in ``clients``.

A company's staff drivers are ordinary clients linked through ``company_members``:
their ID, licence, sign-in and private trips stay their own.
"""
from sqlalchemy import (
    JSON, Boolean, CheckConstraint, Column, DateTime, ForeignKey, Index, Integer, String, Text, UniqueConstraint, text,
)
from sqlalchemy.orm import relationship

from app.core.phone import standard_phone_fields
from app.core.standard_text import (
    person_name_fields, standard_email_fields, standard_website_fields, tax_pin_fields,
)
from app.db.database import AuditMixin, Base

COMPANY_STATUSES = ("pending", "approved", "rejected", "suspended")
CONTACT_ROLES = ("admin", "finance", "signatory")


class Company(Base, AuditMixin):
    __tablename__ = "companies"
    _phones = standard_phone_fields("phone")
    _emails = standard_email_fields("email")
    _websites = standard_website_fields("website")
    # Registration numbers are tidied like PINs, so the same one is always spelled the same.
    _pins = tax_pin_fields("tax_id", "registration_number")

    id = Column(Integer, primary_key=True)
    tenant_id = Column(Integer, ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False)
    country = Column(String(2), nullable=False, default="KE", server_default="KE")
    # As registered, in the company's own spelling ("Safaricom PLC").
    name = Column(String(200), nullable=False)
    trading_name = Column(String(200), nullable=True)
    company_type = Column(String(30), nullable=True)
    registration_number = Column(String(60), nullable=True)
    tax_id = Column(String(30), nullable=True)
    address = Column(String(500), nullable=True)
    phone = Column(String(50), nullable=True)
    email = Column(String(255), nullable=True)
    website = Column(String(255), nullable=True)
    notes = Column(Text, nullable=True)

    status = Column(String(20), nullable=False, default="pending", server_default="pending")
    # Why it was rejected, suspended or sent back to pending.
    status_reason = Column(String(500), nullable=True)
    approved_at = Column(DateTime(timezone=True), nullable=True)
    approved_by = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    # An admin allowed this company's free email addresses, and why.
    free_email_reason = Column(String(500), nullable=True)
    free_email_allowed_at = Column(DateTime(timezone=True), nullable=True)
    free_email_allowed_by = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    is_archived = Column(Boolean, nullable=False, default=False, server_default="false")
    archived_at = Column(DateTime(timezone=True), nullable=True)

    contacts = relationship("CompanyContact", cascade="all, delete-orphan", lazy="selectin")
    documents = relationship("CompanyDocument", cascade="all, delete-orphan", lazy="selectin")

    __table_args__ = (
        CheckConstraint("status IN ('pending', 'approved', 'rejected', 'suspended')", name="ck_companies_status"),
        UniqueConstraint("tenant_id", "tax_id", name="uq_companies_tenant_tax_id"),
        UniqueConstraint("tenant_id", "registration_number", name="uq_companies_tenant_registration"),
        Index("ix_companies_tenant_archived_status", "tenant_id", "is_archived", "status"),
    )


class CompanyContact(Base, AuditMixin):
    __tablename__ = "company_contacts"
    _phones = standard_phone_fields("phone")
    _emails = standard_email_fields("email")
    _people = person_name_fields("full_name")

    id = Column(Integer, primary_key=True)
    tenant_id = Column(Integer, ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False, index=True)
    company_id = Column(Integer, ForeignKey("companies.id", ondelete="CASCADE"), nullable=False)
    role = Column(String(20), nullable=False)
    full_name = Column(String(255), nullable=False)
    job_title = Column(String(120), nullable=True)
    phone = Column(String(50), nullable=True)
    email = Column(String(255), nullable=True)

    __table_args__ = (
        CheckConstraint("role IN ('admin', 'finance', 'signatory')", name="ck_company_contacts_role"),
        UniqueConstraint("company_id", "role", name="uq_company_contacts_role"),
    )


class CompanyDocument(Base, AuditMixin):
    __tablename__ = "company_documents"

    id = Column(Integer, primary_key=True)
    tenant_id = Column(Integer, ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False, index=True)
    company_id = Column(Integer, ForeignKey("companies.id", ondelete="CASCADE"), nullable=False)
    kind = Column(String(40), nullable=False)
    url = Column(String(500), nullable=False)
    file_name = Column(String(255), nullable=True)
    content_type = Column(String(100), nullable=True)

    __table_args__ = (UniqueConstraint("company_id", "kind", name="uq_company_documents_kind"),)


class CompanyMember(Base, AuditMixin):
    """A client who drives for a company. ``left_at`` empty = still does; old rows are history."""
    __tablename__ = "company_members"
    _emails = standard_email_fields("work_email")

    id = Column(Integer, primary_key=True)
    tenant_id = Column(Integer, ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False, index=True)
    company_id = Column(Integer, ForeignKey("companies.id", ondelete="CASCADE"), nullable=False, index=True)
    client_id = Column(Integer, ForeignKey("clients.id", ondelete="CASCADE"), nullable=False)
    # Their address at the company. Their own email (and sign-in) stays on the client.
    work_email = Column(String(255), nullable=True)
    left_at = Column(DateTime(timezone=True), nullable=True)
    removed_by = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)

    client = relationship("Client")
    company = relationship("Company")

    __table_args__ = (
        Index("ix_company_members_client", "client_id"),
        # One company at a time (user decision 2027-01-02).
        Index("uq_company_members_current", "client_id", unique=True, postgresql_where=text("left_at IS NULL")),
    )


class CompanyTerms(Base, AuditMixin):
    """One version of the company terms, sent to be signed by link (app/companies/terms.py).
    Until it is signed it shows the live wording and details; signing freezes both."""
    __tablename__ = "company_terms"
    _people = person_name_fields("signer_name")

    id = Column(Integer, primary_key=True)
    tenant_id = Column(Integer, ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False, index=True)
    company_id = Column(Integer, ForeignKey("companies.id", ondelete="CASCADE"), nullable=False)
    version = Column(Integer, nullable=False)
    status = Column(String(20), nullable=False, default="sent", server_default="sent")
    share_token = Column(String(36), nullable=True, unique=True)
    share_token_expires_at = Column(DateTime(timezone=True), nullable=True)

    signer_name = Column(String(255), nullable=True)
    signer_title = Column(String(120), nullable=True)
    signature_url = Column(String(500), nullable=True)
    signed_at = Column(DateTime(timezone=True), nullable=True)
    # As signed: the clauses, and the company's and agency's details.
    clauses = Column(JSON(none_as_null=True), nullable=True)
    parties = Column(JSON(none_as_null=True), nullable=True)
    # Of the clauses, to tell whether the agency's wording has changed since.
    wording_hash = Column(String(64), nullable=True)

    __table_args__ = (
        CheckConstraint("status IN ('sent', 'signed')", name="ck_company_terms_status"),
        UniqueConstraint("company_id", "version", name="uq_company_terms_version"),
        # One version waiting to be signed at a time.
        Index("uq_company_terms_waiting", "company_id", unique=True, postgresql_where=text("status = 'sent'")),
    )
