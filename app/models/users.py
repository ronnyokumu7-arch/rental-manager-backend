import enum
from sqlalchemy import Boolean, CheckConstraint, Column, Date, DateTime, Enum, ForeignKey, Integer, String, Index, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import relationship
from app.core.phone import standard_phone_fields
from app.core.standard_text import person_name_fields, standard_email_fields
from app.db.database import Base, AuditMixin

class UserRole(str, enum.Enum):
    super_admin = "super_admin"
    tenant_admin = "tenant_admin"
    tenant_staff = "tenant_staff"

class User(Base, AuditMixin):
    __tablename__ = "users"
    _phones = standard_phone_fields("phone_number")
    _emails = standard_email_fields("email")
    _people = person_name_fields("full_name")
    
    id = Column(Integer, primary_key=True, index=True)
    tenant_id = Column(Integer, ForeignKey("tenants.id", ondelete="CASCADE"), nullable=True)
    
    # Core Identity
    full_name = Column(String(255), nullable=False)
    email = Column(String(255), unique=True, index=True, nullable=False)
    password_hash = Column(String(255), nullable=True)
    avatar_url = Column(String(500), nullable=True)
    
    # UI Preferences
    theme_preference = Column(String(20), nullable=True, default="system", server_default="system")
    density_preference = Column(String(20), nullable=True, default="comfortable", server_default="comfortable")
    
    # Contact & Role Details
    phone_number = Column(String(30), nullable=True)
    department = Column(String(100), nullable=True)
    job_title = Column(String(100), nullable=True)
    
    # Security & Access
    permissions = Column(JSONB, nullable=False, server_default=text("'[]'::jsonb"), default=list)
    two_factor_enabled = Column(Boolean, nullable=False, default=False, server_default="false")
    failed_login_attempts = Column(Integer, nullable=False, default=0, server_default="0")
    account_locked_until = Column(DateTime(timezone=True), nullable=True)
    last_login_at = Column(DateTime(timezone=True), nullable=True)
    # Access tokens issued before this stop working (set on every password change).
    password_changed_at = Column(DateTime(timezone=True), nullable=True)
    # Set when an admin signs this person out everywhere; sign-ins from before it stop working.
    sessions_ended_at = Column(DateTime(timezone=True), nullable=True)

    @property
    def sessions_valid_from(self):
        """Sign-ins (access and refresh tokens) from before this moment are over."""
        stamps = [s for s in (self.password_changed_at, self.sessions_ended_at) if s is not None]
        return max(stamps) if stamps else None
    
    # Compliance (Required for Drivers/Staff)
    id_number = Column(String(50), nullable=True)
    id_image_url = Column(String(500), nullable=True)
    dl_number = Column(String(50), nullable=True)
    dl_image_url = Column(String(500), nullable=True)
    dl_expiry = Column(Date, nullable=True)
    
    # Account Status
    is_active = Column(Boolean, nullable=False, default=True, server_default="true")
    is_suspended = Column(Boolean, nullable=False, default=False, server_default="false")
    suspension_reason = Column(String(500), nullable=True)
    
    # Verification & Onboarding Lifecycle
    email_verified = Column(Boolean, nullable=False, default=False, server_default="false")
    phone_verified = Column(Boolean, nullable=False, default=False, server_default="false")
    is_onboarded = Column(Boolean, nullable=False, default=False, server_default="false")
    
    # Agency Owner Flag
    is_tenant_owner = Column(Boolean, nullable=False, default=False, server_default="false")
    
    # Invite System
    invite_token = Column(String(100), unique=True, index=True, nullable=True)
    invite_expires_at = Column(DateTime(timezone=True), nullable=True)
    
    role = Column(
        Enum(UserRole),
        nullable=False,
        default=UserRole.tenant_staff,
        server_default=UserRole.tenant_staff.value,
    )
    
    # Relationships
    tenant = relationship("Tenant", back_populates="users", foreign_keys="[User.tenant_id]")
    password_reset_tokens = relationship(
        "PasswordResetToken",
        foreign_keys="[PasswordResetToken.user_id]",
        back_populates="user",
        cascade="all, delete-orphan",
    )
    activity_logs = relationship(
        "ActivityLog",
        foreign_keys="[ActivityLog.user_id]",
        back_populates="user",
        cascade="all, delete-orphan",
    )
    refresh_tokens = relationship(
        "RefreshToken",
        foreign_keys="[RefreshToken.user_id]",
        back_populates="user",
        cascade="all, delete-orphan",
    )
    assigned_tasks = relationship("Task", foreign_keys="[Task.user_id]", back_populates="user")
    created_tasks = relationship("Task", foreign_keys="[Task.created_by]", back_populates="creator")
    recorded_payments = relationship(
        "Payment",
        foreign_keys="[Payment.recorded_by]",
        back_populates="recorded_by_user",
        cascade="all, delete-orphan",
    )

    # Indexes
    __table_args__ = (
        Index("ix_users_tenant_status_created", "tenant_id", "is_active", "is_suspended", "created_at"),
        Index("ix_users_tenant_role_created", "tenant_id", "role", "created_at"),
        Index("ix_users_tenant_last_login", "tenant_id", "last_login_at"),
        CheckConstraint("failed_login_attempts >= 0", name="ck_users_failed_login_attempts_non_negative"),
    )
