"""Website keys and website enquiries."""
import enum

from sqlalchemy import (
    Column, DateTime, Enum, ForeignKey, Index, Integer, String, Text, func,
)

from app.db.database import AuditMixin, Base


class WebsiteKey(Base):
    """A secret that lets one agency's website read that agency's listed cars.

    Only a SHA-256 hash of the key is stored; the key itself is shown once,
    when it is made. Revoking sets revoked_at, and the website stops working
    at once.
    """

    __tablename__ = "website_keys"

    id = Column(Integer, primary_key=True)
    tenant_id = Column(Integer, ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False)
    key_hash = Column(String(64), nullable=False, unique=True)
    # First characters of the key ("rgw_ab12…"), so staff can tell keys apart.
    key_prefix = Column(String(16), nullable=False)
    label = Column(String(80), nullable=True)
    created_by = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    last_used_at = Column(DateTime(timezone=True), nullable=True)
    revoked_at = Column(DateTime(timezone=True), nullable=True)

    __table_args__ = (Index("ix_website_keys_tenant", "tenant_id"),)


class WebsiteEnquiryStatus(str, enum.Enum):
    new = "new"
    contacted = "contacted"
    booked = "booked"
    closed = "closed"


class WebsiteEnquiry(Base, AuditMixin):
    """A customer's request sent from the agency's website.

    It never holds a car: a stranger can't block the fleet. Staff call the
    customer and make the booking in the app.
    """

    __tablename__ = "website_enquiries"

    id = Column(Integer, primary_key=True)
    tenant_id = Column(Integer, ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False)
    status = Column(
        Enum(WebsiteEnquiryStatus, name="websiteenquirystatus"),
        nullable=False,
        default=WebsiteEnquiryStatus.new,
        server_default=WebsiteEnquiryStatus.new.value,
    )

    # What they asked for. The model group, not a single car: staff pick the car.
    service = Column(String(30), nullable=False)          # self_drive | with_driver | airport_pickup
    group_key = Column(String(160), nullable=True)        # e.g. "toyota|prado|7"
    car_label = Column(String(160), nullable=True)        # e.g. "Toyota Prado · 7 seats"
    pickup_place = Column(String(160), nullable=False)
    pickup_at = Column(DateTime(timezone=True), nullable=False)
    return_at = Column(DateTime(timezone=True), nullable=True)   # empty for airport pickups
    flight = Column(String(40), nullable=True)
    # What the website showed as the price, so staff see what the customer expects.
    quoted_total = Column(Integer, nullable=True)

    # Who they are.
    full_name = Column(String(120), nullable=False)
    phone = Column(String(40), nullable=False)
    email = Column(String(255), nullable=True)
    emergency_name = Column(String(120), nullable=True)
    emergency_phone = Column(String(40), nullable=True)
    message = Column(Text, nullable=True)

    # Keyed hash of the sender's address: counts repeats without keeping the address.
    ip_hash = Column(String(64), nullable=True)
    booking_id = Column(Integer, ForeignKey("bookings.id", ondelete="SET NULL"), nullable=True)

    __table_args__ = (
        Index("ix_website_enquiries_tenant_status_created", "tenant_id", "status", "created_at"),
        Index("ix_website_enquiries_ip_created", "ip_hash", "created_at"),
    )
