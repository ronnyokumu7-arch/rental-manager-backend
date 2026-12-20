"""Partner module data model.

Partners (vehicle owners) are suppliers, not agency staff: they have their own
accounts, login and notifications and are never rows in ``users``.

``partner_trips`` is the module's own copy of the facts it needs about trips on
partner cars. It holds no client details and no client pricing, so partners
can read it directly under RLS without any access to ``bookings``.
"""
import enum

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Column,
    Date,
    DateTime,
    Enum,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.orm import relationship

from app.db.database import AuditMixin, Base


class Partner(Base, AuditMixin):
    __tablename__ = "partners"

    id = Column(Integer, primary_key=True)
    # One agency per partner for now. The marketplace (v2/v3) replaces this with
    # a partner_agency_links table; nothing else about the identity changes.
    tenant_id = Column(Integer, ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False, index=True)

    full_name = Column(String(255), nullable=False)
    # Globally unique, case-insensitive (unique index on lower(email)).
    email = Column(String(255), nullable=False)
    phone_number = Column(String(30), nullable=True)
    avatar_url = Column(String(500), nullable=True)
    password_hash = Column(String(255), nullable=True)
    password_changed_at = Column(DateTime(timezone=True), nullable=True)

    mpesa_phone = Column(String(50), nullable=True)
    bank_name = Column(String(100), nullable=True)
    bank_account_number = Column(String(100), nullable=True)
    bank_account_name = Column(String(100), nullable=True)

    id_number = Column(String(50), nullable=True)
    id_image_url = Column(String(500), nullable=True)
    email_verified = Column(Boolean, nullable=False, default=False, server_default="false")

    is_active = Column(Boolean, nullable=False, default=True, server_default="true")
    is_suspended = Column(Boolean, nullable=False, default=False, server_default="false")
    suspension_reason = Column(String(500), nullable=True)
    failed_login_attempts = Column(Integer, nullable=False, default=0, server_default="0")
    account_locked_until = Column(DateTime(timezone=True), nullable=True)
    last_login_at = Column(DateTime(timezone=True), nullable=True)

    # Only a hash of the invite token is stored.
    invite_token_hash = Column(String(128), nullable=True)
    invite_expires_at = Column(DateTime(timezone=True), nullable=True)
    # Only a hash of the password-reset token is stored.
    password_reset_token_hash = Column(String(128), nullable=True)
    password_reset_expires_at = Column(DateTime(timezone=True), nullable=True)

    tenant = relationship("Tenant", foreign_keys=[tenant_id])

    __table_args__ = (
        Index("uq_partners_email_lower", func.lower(email), unique=True),
        UniqueConstraint("invite_token_hash", name="uq_partners_invite_token_hash"),
        UniqueConstraint("password_reset_token_hash", name="uq_partners_password_reset_token_hash"),
        # Login finds accounts through RLS by exact email, so emails must be stored lowercase.
        CheckConstraint("email = lower(email)", name="ck_partners_email_lowercase"),
        CheckConstraint("failed_login_attempts >= 0", name="ck_partners_failed_logins_non_negative"),
    )


class PartnerRefreshToken(Base):
    __tablename__ = "partner_refresh_tokens"

    id = Column(Integer, primary_key=True)
    tenant_id = Column(Integer, ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False)
    partner_id = Column(Integer, ForeignKey("partners.id", ondelete="CASCADE"), nullable=False)
    token_hash = Column(String(255), nullable=False)
    expires_at = Column(DateTime(timezone=True), nullable=False)
    revoked = Column(Boolean, nullable=False, default=False, server_default="false")
    revoked_at = Column(DateTime(timezone=True), nullable=True)
    # Set ONLY when the token was revoked because it was rotated. The race grace
    # window applies to rotated tokens alone, never to logout or theft revocation.
    rotated_at = Column(DateTime(timezone=True), nullable=True)
    user_agent = Column(String(500), nullable=True)
    ip_address = Column(String(45), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    __table_args__ = (
        UniqueConstraint("token_hash", name="uq_partner_refresh_tokens_hash"),
        CheckConstraint("expires_at > created_at", name="ck_partner_refresh_tokens_valid_expiry"),
        Index("ix_partner_refresh_tokens_partner_active", "partner_id", "revoked", "expires_at"),
    )


class PartnerNotification(Base):
    __tablename__ = "partner_notifications"

    id = Column(Integer, primary_key=True)
    tenant_id = Column(Integer, ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False)
    partner_id = Column(Integer, ForeignKey("partners.id", ondelete="CASCADE"), nullable=False)
    type = Column(String(50), nullable=False)
    title = Column(String(255), nullable=False)
    message = Column(Text, nullable=False)
    action_url = Column(String(500), nullable=True)
    is_read = Column(Boolean, nullable=False, default=False, server_default="false")
    read_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    __table_args__ = (
        Index(
            "ix_partner_notifications_partner_unread",
            "tenant_id", "partner_id", "is_read", "created_at",
        ),
    )


class PartnerTripStatus(str, enum.Enum):
    active = "active"
    completed = "completed"
    cancelled = "cancelled"


class PartnerTrip(Base, AuditMixin):
    __tablename__ = "partner_trips"

    id = Column(Integer, primary_key=True)
    tenant_id = Column(Integer, ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False)
    partner_id = Column(Integer, ForeignKey("partners.id", ondelete="RESTRICT"), nullable=False)
    vehicle_id = Column(Integer, ForeignKey("vehicles.id", ondelete="SET NULL"), nullable=True)
    # Kept when a booking is deleted so the partner's earnings history survives.
    booking_id = Column(Integer, ForeignKey("bookings.id", ondelete="SET NULL"), nullable=True)

    status = Column(
        Enum(PartnerTripStatus, name="partnertripstatus"),
        nullable=False,
        default=PartnerTripStatus.active,
        server_default=PartnerTripStatus.active.value,
    )
    started_at = Column(DateTime(timezone=True), nullable=False)
    ended_at = Column(DateTime(timezone=True), nullable=True)
    scheduled_return_at = Column(DateTime(timezone=True), nullable=True)
    destination = Column(String(255), nullable=True)

    # Partner's rate, frozen when the trip started.
    rate = Column(Numeric(10, 2), nullable=True)
    rate_type = Column(String(20), nullable=True)

    __table_args__ = (
        UniqueConstraint("tenant_id", "booking_id", name="uq_partner_trips_tenant_booking"),
        CheckConstraint("ended_at IS NULL OR ended_at >= started_at", name="ck_partner_trips_end_after_start"),
        CheckConstraint("(status = 'active') = (ended_at IS NULL)", name="ck_partner_trips_status_matches_end"),
        CheckConstraint("rate IS NULL OR rate >= 0", name="ck_partner_trips_rate_non_negative"),
        Index("ix_partner_trips_tenant_partner_started", "tenant_id", "partner_id", "started_at"),
        Index("ix_partner_trips_vehicle_started", "vehicle_id", "started_at"),
        Index(
            "uq_partner_trips_one_active_per_vehicle",
            "vehicle_id",
            unique=True,
            postgresql_where=text("status = 'active'"),
        ),
    )


class PartnerLedgerEntryType(str, enum.Enum):
    earning = "earning"
    deduction = "deduction"
    payout = "payout"


class PartnerLedgerEntry(Base, AuditMixin):
    """Append-only money record. Corrections are new entries, never edits."""

    __tablename__ = "partner_ledger_entries"

    id = Column(Integer, primary_key=True)
    tenant_id = Column(Integer, ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False)
    partner_id = Column(Integer, ForeignKey("partners.id", ondelete="RESTRICT"), nullable=False)
    vehicle_id = Column(Integer, ForeignKey("vehicles.id", ondelete="SET NULL"), nullable=True)
    trip_id = Column(Integer, ForeignKey("partner_trips.id", ondelete="RESTRICT"), nullable=True)
    entry_type = Column(Enum(PartnerLedgerEntryType, name="partnerledgerentrytype"), nullable=False)
    amount = Column(Numeric(12, 2), nullable=False)
    currency_code = Column(String(3), nullable=False, default="KES", server_default="KES")
    day_index = Column(Integer, nullable=True)
    period_date = Column(Date, nullable=True)
    description = Column(Text, nullable=False)

    __table_args__ = (
        UniqueConstraint("trip_id", "day_index", name="uq_partner_ledger_trip_day"),
        CheckConstraint("amount > 0", name="ck_partner_ledger_amount_positive"),
        CheckConstraint(
            "entry_type <> 'earning' OR (trip_id IS NOT NULL AND day_index >= 1 AND period_date IS NOT NULL)",
            name="ck_partner_ledger_earning_has_trip_day",
        ),
        Index("ix_partner_ledger_tenant_partner_created", "tenant_id", "partner_id", "created_at"),
        Index("ix_partner_ledger_vehicle", "vehicle_id", "created_at"),
    )
