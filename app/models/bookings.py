"""
Booking model — core rental transaction record.
"""
import enum
from datetime import datetime

from sqlalchemy import (
    Boolean, CheckConstraint, Column, DateTime, Enum, ForeignKey,
    Integer, Numeric, String, Index, UniqueConstraint, Text, JSON, text,
)
from sqlalchemy.orm import relationship
from sqlalchemy.sql import func

from app.core.phone import standard_phone_fields
from app.core.standard_text import person_name_fields
from app.db.database import Base, AuditMixin


class BookingStatus(str, enum.Enum):
    pending = "pending"
    confirmed = "confirmed"
    active = "active"
    completed = "completed"
    cancelled = "cancelled"


class CancellationReason(str, enum.Enum):
    client_cancelled = "client_cancelled"
    agency_cancelled = "agency_cancelled"
    no_show = "no_show"
    expired_unpaid = "expired_unpaid"


class EarlyEndReason(str, enum.Enum):
    """Why the agency ended a running trip early. Values mirror
    app.partners.end_reasons; vehicle_fault changes how a partner's car earns."""
    vehicle_change = "vehicle_change"          # client wants a different car
    client_ended_early = "client_ended_early"  # client returned the car early
    vehicle_fault = "vehicle_fault"            # car broke down / can't continue
    other = "other"


class Booking(Base, AuditMixin):
    __tablename__ = "bookings"
    _phones = standard_phone_fields("client_driver_phone")
    _people = person_name_fields("client_driver_name")

    id = Column(Integer, primary_key=True, index=True)
    booking_number = Column(String(20), index=True, nullable=False)
    tenant_id = Column(Integer, ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False)
    client_id = Column(Integer, ForeignKey("clients.id", ondelete="CASCADE"), nullable=False, index=True)
    vehicle_id = Column(Integer, ForeignKey("vehicles.id", ondelete="CASCADE"), nullable=False, index=True)

    # The company that pays, when it isn't the client (app/companies/booking.py). Empty: a private trip.
    company_id = Column(Integer, ForeignKey("companies.id", name="fk_bookings_company"), nullable=True)
    # The company's own order number (LPO), and who there approved the trip.
    company_order_number = Column(String(60), nullable=True)
    company_approved_by = Column(String(150), nullable=True)
    # An agency admin let this one trip start before the company signed its terms, and why.
    company_terms_waived_at = Column(DateTime(timezone=True), nullable=True)
    company_terms_waived_by = Column(Integer, ForeignKey("users.id", name="fk_bookings_terms_waived_by", ondelete="SET NULL"), nullable=True)
    company_terms_waived_reason = Column(String(500), nullable=True)

    driver_id = Column(Integer, ForeignKey("drivers.id", ondelete="SET NULL"), nullable=True, index=True)
    client_provided_driver = Column(Boolean, nullable=False, default=False)
    client_driver_name = Column(String(150), nullable=True)
    client_driver_phone = Column(String(30), nullable=True)

    destination = Column(String(255), nullable=True)
    pickup_location = Column(String(255), nullable=True)
    return_location = Column(String(255), nullable=True)

    start_date = Column(DateTime(timezone=True), nullable=False)
    end_date = Column(DateTime(timezone=True), nullable=False)
    original_end_date = Column(DateTime(timezone=True), nullable=True)

    service_type = Column(String(30), nullable=False, default="selfdrive", server_default="selfdrive", index=True)
    service_details = Column(JSON, nullable=True)

    pickup_at = Column(DateTime(timezone=True), nullable=True)
    scheduled_return_at = Column(DateTime(timezone=True), nullable=True)
    actual_return_at = Column(DateTime(timezone=True), nullable=True)

    pricing_day_hours = Column(Integer, nullable=True)
    pricing_grace_minutes = Column(Integer, nullable=True)
    pricing_overtime_hourly_rate = Column(Numeric(10, 2), nullable=True)

    daily_rate = Column(Numeric(10, 2), nullable=True)
    total_amount = Column(Numeric(10, 2), nullable=False)
    currency_code = Column(String(3), default="KES", nullable=False)
    
    billable_days = Column(Integer, nullable=True)
    computed_total = Column(Numeric(10, 2), nullable=True)
    manually_adjusted = Column(Boolean, default=False, nullable=False)
    price_note = Column(Text, nullable=True)
    # Staff notes ("client calls on landing", "child seat"). Never shown to the client or a partner.
    notes = Column(Text, nullable=True)

    toll_fees = Column(Numeric(10, 2), nullable=False, default=0, server_default="0")
    parking_fees = Column(Numeric(10, 2), nullable=False, default=0, server_default="0")
    delivery_fee = Column(Numeric(10, 2), nullable=False, default=0, server_default="0") # NEW

    status = Column(Enum(BookingStatus), default=BookingStatus.pending, nullable=False, index=True)

    cancellation_reason = Column(String(30), nullable=True)
    # Set only when the agency ended a running trip early (EarlyEndReason value).
    early_end_reason = Column(String(30), nullable=True)
    cancelled_at = Column(DateTime(timezone=True), nullable=True)
    cancelled_by = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)

    is_archived = Column(Boolean, default=False, nullable=False)
    archived_at = Column(DateTime(timezone=True), nullable=True)

    # ── Close-out (phase 7) ──
    # Security deposit asked for this booking (copied from the car; staff can change
    # it until check-in). Held money: paid on its own "deposit" invoice.
    deposit_amount = Column(Numeric(10, 2), nullable=False, default=0, server_default="0")
    # Odometer readings (km). Pickup: when the trip starts; return: at check-in.
    pickup_mileage = Column(Integer, nullable=True)
    return_mileage = Column(Integer, nullable=True)
    # When the car was checked in (mileage, extra charges, deposit settled).
    checked_in_at = Column(DateTime(timezone=True), nullable=True)
    checked_in_by = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    check_in_note = Column(Text, nullable=True)

    # Relationships
    tenant = relationship("Tenant", back_populates="bookings", foreign_keys=[tenant_id])
    client = relationship("Client", back_populates="bookings", foreign_keys=[client_id])
    vehicle = relationship("Vehicle", back_populates="bookings", foreign_keys=[vehicle_id])
    # Loads with the booking, so its papers never fall back to the driver's name. Costs no
    # query when no booking in the result has a company.
    company = relationship("Company", foreign_keys=[company_id], lazy="selectin")
    
    driver = relationship("Driver", back_populates="bookings", foreign_keys=[driver_id])
    invoices = relationship("Invoice", back_populates="booking")
    contract = relationship("Contract", back_populates="booking", uselist=False)
    airport_transfer = relationship("AirportTransfer", back_populates="booking", uselist=False)

    @property
    def company_name(self):
        """For lists. Never triggers a query."""
        company = self.__dict__.get("company")
        return company.name if company else None

    __table_args__ = (
        UniqueConstraint("tenant_id", "booking_number", name="uq_bookings_tenant_booking_number"),
        CheckConstraint("end_date > start_date", name="ck_bookings_valid_date_range"),
        CheckConstraint(
            "early_end_reason IS NULL OR early_end_reason IN "
            "('vehicle_change', 'client_ended_early', 'vehicle_fault', 'other')",
            name="ck_bookings_early_end_reason",
        ),
        CheckConstraint("total_amount >= 0", name="ck_bookings_total_amount_non_negative"),
        CheckConstraint("deposit_amount >= 0", name="ck_bookings_deposit_non_negative"),
        CheckConstraint(
            "return_mileage IS NULL OR pickup_mileage IS NULL OR return_mileage >= pickup_mileage",
            name="ck_bookings_return_mileage_after_pickup",
        ),
        CheckConstraint("daily_rate >= 0", name="ck_bookings_daily_rate_non_negative"),
        CheckConstraint("toll_fees >= 0", name="ck_bookings_toll_fees_non_negative"),
        CheckConstraint("parking_fees >= 0", name="ck_bookings_parking_fees_non_negative"),
        CheckConstraint("delivery_fee >= 0", name="ck_bookings_delivery_fee_non_negative"),
        CheckConstraint("scheduled_return_at IS NULL OR pickup_at IS NULL OR scheduled_return_at > pickup_at", name="ck_bookings_valid_schedule"),
        Index("ix_bookings_company", "company_id", postgresql_where=text("company_id IS NOT NULL")),
        Index("ix_bookings_tenant_dates", "tenant_id", "start_date", "end_date"),
        Index("ix_bookings_tenant_status_created", "tenant_id", "status", "created_at"),
        Index("ix_bookings_tenant_created", "tenant_id", "created_at"),
        Index("ix_bookings_tenant_archived", "tenant_id", "is_archived", "created_at"),
        Index("ix_bookings_vehicle_utilization", "tenant_id", "vehicle_id", "start_date", "end_date"),
        Index("ix_bookings_driver_availability", "tenant_id", "driver_id", "start_date", "end_date"),
    )
