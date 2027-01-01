import enum
from sqlalchemy import Boolean, CheckConstraint, Column, Date, DateTime, Enum, ForeignKey, Integer, String, Text, UniqueConstraint, Index
from sqlalchemy.orm import relationship
from app.core.phone import standard_phone_fields
from app.core.standard_text import person_name_fields, standard_email_fields, tax_pin_fields
from app.db.database import Base, AuditMixin

class ClientStatus(str, enum.Enum):
    pending = "pending"
    active = "active"
    inactive = "inactive"
    suspended = "suspended"

class IdType(str, enum.Enum):
    """✅ IDENTITY SLOT: which document `id_number` currently holds."""
    national_id = "national_id"
    passport = "passport"

class ClientVerificationStatus(str, enum.Enum):
    """
    ✅ VETTING TRACK (separate from lifecycle status — orthogonal states).
    String-backed column (no ALTER TYPE pain); this enum is the code-level contract.
    unverified → sent → under_review → verified
                                    ↘ rejected (retryable)
    """
    unverified = "unverified"
    sent = "sent"
    under_review = "under_review"
    verified = "verified"
    rejected = "rejected"


class Client(Base, AuditMixin):
    __tablename__ = "clients"
    _phones = standard_phone_fields("phone", "driver_phone", "next_of_kin_phone")
    _emails = standard_email_fields("email")
    _people = person_name_fields("first_name", "last_name", "full_name", "driver_full_name", "next_of_kin_name")
    _pins = tax_pin_fields("tax_pin")
    
    id = Column(Integer, primary_key=True, index=True)
    tenant_id = Column(Integer, ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False)
    
    # ✅ NAME SPLIT (additive): structured names; full_name stays the display source
    # of truth (concatenated server-side at create/update). Legacy rows keep NULLs.
    first_name = Column(String(120), nullable=True)
    last_name = Column(String(120), nullable=True)

    # Core Identity (with bounded lengths for DB safety)
    full_name = Column(String(255), nullable=False)
    email = Column(String(255), nullable=True)
    phone = Column(String(50), nullable=False, index=True)

    # ✅ IDENTITY SLOT: id_type + id_number = ONE display slot, no null states.
    # Existing rows backfill to national_id via server_default.
    # App-level schemas enforce "must pick one" for NEW onboarding.
    id_type = Column(
        Enum(IdType),
        nullable=False,
        default=IdType.national_id,
        server_default=IdType.national_id.value,
    )
    id_number = Column(String(50), nullable=True)  # value of the selected document

    dl_number = Column(String(50), nullable=True)
    # Optional KRA PIN (or a foreign tax ID), printed on invoices and receipts.
    tax_pin = Column(String(20), nullable=True)
    dl_expiry = Column(Date, nullable=True)
    # ✅ NEW: DL issue date → experience = (today - issued). Stored as date,
    # derived on read (never store computed years — they go stale).
    dl_issued_date = Column(Date, nullable=True)

    # ✅ CLIENT-OWNED PERSONAL DRIVER (own_driver arrangement only)
    # These fields belong to the client record — a personal driver is part
    # of the client's "pack", not a pool Driver row. Stored inline so the
    # client endpoint is the single source of truth for the client's driver.
    driver_full_name = Column(String(150), nullable=True)
    driver_phone = Column(String(30), nullable=True)
    driver_id_number = Column(String(50), nullable=True)
    driver_dl_number = Column(String(50), nullable=True)
    driver_dl_expiry = Column(Date, nullable=True)
    driver_dl_issued_date = Column(Date, nullable=True)
    driver_id_image_front = Column(String(500), nullable=True)
    driver_dl_image_front = Column(String(500), nullable=True)

    # ✅ DRIVING ARRANGEMENT: who is behind the wheel for this client's bookings.
    driving_arrangement = Column(
        String(20),
        nullable=False,
        default="pending",
        server_default="pending",
    )
    
    status = Column(
        Enum(ClientStatus),
        nullable=False, 
        default=ClientStatus.pending,
        server_default=ClientStatus.pending.value,
    )

    # ✅ VETTING TRACK (String-backed, check-constrained — ships new values freely)
    verification_status = Column(
        String(20),
        nullable=False,
        default=ClientVerificationStatus.unverified.value,
        server_default=ClientVerificationStatus.unverified.value,
    )
    verification_token = Column(String(64), nullable=True, unique=True)
    verification_expires_at = Column(DateTime(timezone=True), nullable=True)
    # ✅ Camera-only capture binding person ↔ physical ID (the fraud gate)
    selfie_with_id_image = Column(String(500), nullable=True)
    vetted_at = Column(DateTime(timezone=True), nullable=True)
    vetted_by = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    rejection_notes = Column(Text, nullable=True)

    # Addresses
    residential_address = Column(Text, nullable=True)
    work_address = Column(Text, nullable=True)
    
    # Compliance Documents (URLs bounded to 500 chars)
    id_image_front = Column(String(500), nullable=True)
    id_image_back = Column(String(500), nullable=True)
    dl_image_front = Column(String(500), nullable=True)
    avatar_image = Column(String(500), nullable=True)
    
    # Emergency Contact (✅ exempt from uniqueness; feeds F1/F2 risk flags)
    next_of_kin_name = Column(String(255), nullable=True)
    next_of_kin_phone = Column(String(50), nullable=True)

    # ✅ RISK FLAGS: soft suspicion markers for due diligence before activation.
    # (v2 graduates this to a JSONB risk_flags array for the vetting engine)
    is_flagged = Column(Boolean, nullable=False, default=False, server_default="false")
    flag_notes = Column(Text, nullable=True)

    # Lifecycle & Metadata
    is_archived = Column(Boolean, nullable=False, default=False, server_default="false")
    archived_at = Column(DateTime(timezone=True), nullable=True)

    # ✅ PORTAL AUTHENTICATION (New)
    # Nullable to support legacy clients who haven't been invited to the portal yet.
    password_hash = Column(String(255), nullable=True)
    is_portal_user = Column(Boolean, nullable=False, default=False, server_default="false")

    # ✅ INVITED: made by "Invite client" with just a name and phone. Stays
    # true until the person fills in their link; such rows can't be booked,
    # vetted or archived, only shared again or deleted. invite_expires_at is
    # when the current link stops working (the row goes 7 days after that).
    is_invited = Column(Boolean, nullable=False, default=False, server_default="false")
    invite_expires_at = Column(DateTime(timezone=True), nullable=True)
    last_login_at = Column(DateTime(timezone=True), nullable=True)
    # Portal passes issued before this are refused: set on sign-out, password change
    # and account setup, so one sign-out ends the portal on every device at once.
    sessions_valid_from = Column(DateTime(timezone=True), nullable=True)
    # "Forgot password": only a hash of the emailed reset token is kept (1 hour).
    password_reset_token_hash = Column(String(128), nullable=True)
    password_reset_expires_at = Column(DateTime(timezone=True), nullable=True)
    
    # Relationships
    tenant = relationship("Tenant", back_populates="clients")
    bookings = relationship("Booking", back_populates="client")

    # ✅ CRITICAL INDEXES & CONSTRAINTS:
    __table_args__ = (
        # 1. Hard-block uniqueness (per tenant). NULLs stay distinct in Postgres.
        UniqueConstraint("tenant_id", "phone", name="uq_tenant_phone"),
        # ✅ IDENTITY SLOT: type-aware uniqueness (replaces uq_tenant_id_number)
        UniqueConstraint("tenant_id", "id_type", "id_number", name="uq_tenant_id_slot"),
        # ✅ NEW: email + DL per-tenant uniqueness
        UniqueConstraint("tenant_id", "email", name="uq_tenant_email"),
        UniqueConstraint("tenant_id", "dl_number", name="uq_tenant_dl_number"),
        
        # 2. Main client list view (MOST IMPORTANT)
        Index("ix_clients_tenant_archived_created", "tenant_id", "is_archived", "created_at"),
        
        # 3. Archived clients list view
        Index("ix_clients_tenant_archived_date", "tenant_id", "is_archived", "archived_at"),
        
        # 4. Status filtering (compliance checks + pending review queue)
        Index("ix_clients_tenant_status", "tenant_id", "status"),

        # ✅ 5. Vetting review queue (per-tenant under_review/pending lists)
        Index("ix_clients_tenant_verification", "tenant_id", "verification_status"),

        # ✅ 6. Vetting track values guarded at DB level
        CheckConstraint(
            "verification_status IN ('unverified', 'sent', 'under_review', 'verified', 'rejected')",
            name="ck_clients_verification_status_valid",
        ),

        # ✅ 7. Driving arrangement guard
        CheckConstraint(
            "driving_arrangement IN ('pending', 'self_drive', 'own_driver', 'chauffeur')",
            name="ck_clients_driving_arrangement_valid",
        ),
    )
