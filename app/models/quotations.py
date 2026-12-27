"""Standalone customer quotations that can later be converted into bookings."""
import enum
from sqlalchemy import Column, DateTime, Enum, ForeignKey, Integer, JSON, Numeric, String, Text, Index, UniqueConstraint
from sqlalchemy.orm import relationship
from app.core.phone import standard_phone_fields
from app.core.standard_text import person_name_fields, standard_email_fields
from app.db.database import Base, AuditMixin


class QuotationStatus(str, enum.Enum):
    draft = "draft"
    sent = "sent"
    accepted = "accepted"
    declined = "declined"
    expired = "expired"
    cancelled = "cancelled"


class Quotation(Base, AuditMixin):
    __tablename__ = "quotations"
    _phones = standard_phone_fields("client_phone")
    _emails = standard_email_fields("client_email")
    _people = person_name_fields("client_name")

    id = Column(Integer, primary_key=True, index=True)
    tenant_id = Column(Integer, ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False, index=True)
    client_id = Column(Integer, ForeignKey("clients.id", ondelete="SET NULL"), nullable=True, index=True)
    vehicle_id = Column(Integer, ForeignKey("vehicles.id", ondelete="RESTRICT"), nullable=False, index=True)
    booking_id = Column(Integer, ForeignKey("bookings.id", ondelete="SET NULL"), nullable=True, unique=True, index=True)

    quotation_number = Column(String(30), nullable=False)
    status = Column(Enum(QuotationStatus), nullable=False, default=QuotationStatus.draft, server_default=QuotationStatus.draft.value)
    client_name = Column(String(255), nullable=False)
    client_email = Column(String(255), nullable=True)
    client_phone = Column(String(50), nullable=False)

    service_type = Column(String(30), nullable=False, default="selfdrive", server_default="selfdrive")
    pickup_at = Column(DateTime(timezone=True), nullable=False)
    scheduled_return_at = Column(DateTime(timezone=True), nullable=False)
    pickup_location = Column(String(255), nullable=True)
    return_location = Column(String(255), nullable=True)
    destination = Column(String(255), nullable=True)
    service_details = Column(JSON, nullable=True)
    toll_fees = Column(Numeric(10, 2), nullable=False, default=0, server_default="0")
    parking_fees = Column(Numeric(10, 2), nullable=False, default=0, server_default="0")
    delivery_fee = Column(Numeric(10, 2), nullable=False, default=0, server_default="0")

    daily_rate = Column(Numeric(10, 2), nullable=False)
    amount_due = Column(Numeric(12, 2), nullable=False)
    discount_amount = Column(Numeric(12, 2), nullable=False, default=0, server_default="0")
    currency_code = Column(String(3), nullable=False, default="KES", server_default="KES")
    notes = Column(Text, nullable=True)

    share_token = Column(String(64), nullable=False, unique=True, index=True)
    share_token_expires_at = Column(DateTime(timezone=True), nullable=False)
    accepted_at = Column(DateTime(timezone=True), nullable=True)

    tenant = relationship("Tenant")
    client = relationship("Client")
    vehicle = relationship("Vehicle")
    booking = relationship("Booking")

    __table_args__ = (
        UniqueConstraint("tenant_id", "quotation_number", name="uq_quotations_tenant_number"),
        Index("ix_quotations_tenant_status_created", "tenant_id", "status", "created_at"),
        Index("ix_quotations_expiry", "tenant_id", "status", "share_token_expires_at"),
    )
