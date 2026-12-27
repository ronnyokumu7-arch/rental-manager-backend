import enum
from datetime import datetime
from typing import Optional, TYPE_CHECKING

from sqlalchemy import Boolean, Column, DateTime, Enum, ForeignKey, Integer, String, JSON, Text, Index
from sqlalchemy.orm import relationship

from app.core.phone import standard_phone_fields
from app.core.standard_text import capital_name_fields, person_name_fields, standard_email_fields
from app.db.database import Base, AuditMixin

if TYPE_CHECKING:
    from app.models.payment_gateways.airtel import AirtelMoneyConfig
    from app.models.payment_gateways.stripe import StripeConfig
    from app.models.payment_gateways.paypal import PaypalConfig
    from app.models.payment_gateways.mpesa import MpesaConfig
    from app.models.payment_gateways.bank import BankAccountConfig


class SubscriptionStatus(str, enum.Enum):
    trial = "trial"
    starter_trial = "starter_trial"
    active = "active"
    pending_verification = "pending_verification"
    past_due = "past_due"
    suspended = "suspended"
    cancelled = "cancelled"


class PaymentMethodType(str, enum.Enum):
    mpesa = "mpesa"
    airtel_money = "airtel_money"
    card = "card"
    paypal = "paypal"
    bank = "bank"


class Tenant(Base, AuditMixin):
    __tablename__ = "tenants"
    _phones = standard_phone_fields("phone_number", "admin_phone")
    _emails = standard_email_fields("email", "admin_email")
    _names = capital_name_fields("name")
    _people = person_name_fields("admin_name")

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(150), nullable=False, index=True)
    email = Column(String(255), unique=True, nullable=False, index=True)
    phone_number = Column(String(30), nullable=True)
    owner_id = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True)
    admin_name = Column(String(150), nullable=True)
    admin_email = Column(String(255), nullable=True)
    admin_phone = Column(String(30), nullable=True)
    is_active = Column(Boolean, nullable=False, default=True, server_default="true")
    is_archived = Column(Boolean, nullable=False, default=False, server_default="false")
    suspended_at = Column(DateTime(timezone=True), nullable=True)
    suspension_reason = Column(Text, nullable=True)
    vaulted_at = Column(DateTime(timezone=True), nullable=True)
    vault_reason = Column(Text, nullable=True)
    last_reset_request_at = Column(DateTime(timezone=True), nullable=True)
    email_change_cooldown_until = Column(DateTime(timezone=True), nullable=True)
    admin_email_changed_at = Column(DateTime(timezone=True), nullable=True)
    admin_changed_by_user_id = Column(Integer, ForeignKey("users.id"), nullable=True)
    plan = Column(String(50), nullable=False, default="free_trial", server_default="free_trial")
    subscription_status = Column(Enum(SubscriptionStatus), nullable=False, default=SubscriptionStatus.trial, server_default=SubscriptionStatus.trial.value)
    billing_cycle = Column(String(20), nullable=False, default="monthly", server_default="monthly")
    auto_renew = Column(Boolean, nullable=False, default=True, server_default="true")
    custom_vehicle_limit = Column(Integer, nullable=True)
    trial_ends_at = Column(DateTime(timezone=True), nullable=True)
    subscription_ends_at = Column(DateTime(timezone=True), nullable=True)
    grace_period_ends_at = Column(DateTime(timezone=True), nullable=True)
    default_payment_method = Column(Enum(PaymentMethodType), nullable=True)
    stripe_customer_id = Column(String(100), nullable=True, index=True)
    paypal_payer_id = Column(String(100), nullable=True)
    payment_metadata = Column(JSON, nullable=True)

    # ========================================================================
    # RELATIONSHIPS
    # ========================================================================
    owner = relationship("User", foreign_keys=[owner_id], uselist=False)
    users = relationship("User", back_populates="tenant", cascade="all, delete-orphan", foreign_keys="[User.tenant_id]")
    clients = relationship("Client", back_populates="tenant", cascade="all, delete-orphan")
    vehicles = relationship("Vehicle", back_populates="tenant", cascade="all, delete-orphan")
    bookings = relationship("Booking", back_populates="tenant", cascade="all, delete-orphan")
    airport_transfers = relationship("AirportTransfer", back_populates="tenant", cascade="all, delete-orphan")
    subscriptions = relationship("Subscription", back_populates="tenant", cascade="all, delete-orphan")
    payment_verifications = relationship("PaymentVerification", back_populates="tenant", cascade="all, delete-orphan")
    invoices = relationship("Invoice", back_populates="tenant", cascade="all, delete-orphan")
    payments = relationship("Payment", back_populates="tenant", cascade="all, delete-orphan")
    profile = relationship("TenantProfile", back_populates="tenant", uselist=False, cascade="all, delete-orphan")
    policies = relationship("TenantPolicy", back_populates="tenant", cascade="all, delete-orphan")
    contracts = relationship("Contract", back_populates="tenant", cascade="all, delete-orphan")
    
    tasks = relationship("Task", back_populates="tenant", cascade="all, delete-orphan")
    activity_logs = relationship("ActivityLog", back_populates="tenant", cascade="all, delete-orphan")
    role_templates = relationship("RoleTemplate", back_populates="tenant", cascade="all, delete-orphan")
    refresh_tokens = relationship("RefreshToken", back_populates="tenant", cascade="all, delete-orphan")
    mpesa_config = relationship("MpesaConfig", back_populates="tenant", uselist=False, cascade="all, delete-orphan")
    airtel_config = relationship("AirtelMoneyConfig", back_populates="tenant", uselist=False, cascade="all, delete-orphan")
    bank_accounts = relationship("BankAccountConfig", back_populates="tenant", cascade="all, delete-orphan")
    stripe_config = relationship("StripeConfig", back_populates="tenant", uselist=False, cascade="all, delete-orphan")
    paypal_config = relationship("PaypalConfig", back_populates="tenant", uselist=False, cascade="all, delete-orphan")

    __table_args__ = (
        Index("ix_tenants_active_list", "is_archived", "is_active", "created_at"),
        Index("ix_tenants_subscription_status", "subscription_status", "is_archived"),
        Index("ix_tenants_subscription_expiry", "subscription_status", "subscription_ends_at"),
    )
