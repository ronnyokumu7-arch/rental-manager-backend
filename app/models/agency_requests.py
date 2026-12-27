# app/models/agency_requests.py
"""
Demo requests from the landing site (rentalgarage.co.ke/request-demo).

An agency leaves its details; Rental Garage's super-admins review each request
and decide who to onboard. Nothing is created automatically: approving a
request means a super-admin created the agency from it (tenant_id points at
that agency). Rejecting keeps a private note and tells the requester nothing.

Platform data, not an agency's: row security lets only super-admins and the
system context see or change it (agencies never can).

Only a keyed hash of the visitor's address is kept (ip_hash), to slow down
repeat spam without storing the address itself.
"""
from sqlalchemy import CheckConstraint, Column, DateTime, ForeignKey, Index, Integer, String, Text, func

from app.db.database import Base
from app.core.standard_text import capital_name_fields, person_name_fields, standard_email_fields

NEW = "new"
APPROVED = "approved"
REJECTED = "rejected"
STATUSES = (NEW, APPROVED, REJECTED)

#: Fleet size choices on the form, smallest first.
FLEET_SIZES = ("1-5", "6-15", "16-40", "41+")


class AgencyRequest(Base):
    __tablename__ = "agency_requests"
    _emails = standard_email_fields("email")
    _names = capital_name_fields("agency_name")
    _people = person_name_fields("contact_name")

    id = Column(Integer, primary_key=True)
    agency_name = Column(String(200), nullable=False)
    contact_name = Column(String(150), nullable=False)
    email = Column(String(255), nullable=False)
    phone = Column(String(30), nullable=False)
    fleet_size = Column(String(10), nullable=False)
    town = Column(String(100), nullable=False)
    message = Column(Text, nullable=True)

    status = Column(String(20), nullable=False, default=NEW, server_default=NEW)
    #: The super-admin's private note (never sent to the requester).
    review_note = Column(Text, nullable=True)
    reviewed_by = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    reviewed_at = Column(DateTime(timezone=True), nullable=True)
    #: The agency a super-admin created from this request.
    tenant_id = Column(Integer, ForeignKey("tenants.id", ondelete="SET NULL"), nullable=True)

    ip_hash = Column(String(64), nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())

    __table_args__ = (
        CheckConstraint("status IN ('new', 'approved', 'rejected')", name="ck_agency_requests_status"),
        CheckConstraint("fleet_size IN ('1-5', '6-15', '16-40', '41+')", name="ck_agency_requests_fleet_size"),
        Index("ix_agency_requests_status_created", "status", "created_at"),
        Index("ix_agency_requests_email_created", "email", "created_at"),
        Index("ix_agency_requests_ip_created", "ip_hash", "created_at"),
    )
