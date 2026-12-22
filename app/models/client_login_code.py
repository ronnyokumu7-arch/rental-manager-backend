# app/models/client_login_code.py
"""
✅ One-time email codes and remembered devices for the client portal.

client_login_codes, three uses:
  * purpose='login' — the shared login page (/client/login). The client gives
    email + password; when the password is right we email a code. Proving the
    code opens only the accounts whose record has that email AND that password.
    No agency (tenant_id NULL): visible to the system context only.
  * purpose='login_failure' — one row per wrong password on the shared page,
    so repeated guessing at one email address is paused. System only.
  * purpose='email_change' — a logged-in client confirms a new email address
    before it is saved. Scoped to the client's agency (tenant_id set).

client_trusted_devices: a browser that proved a code and asked to be
remembered skips the code for 30 days, while the email and passwords stay the
same. System only.

Codes, login passes (tickets) and device tokens are stored only as keyed hashes.
"""
from sqlalchemy import (
    CheckConstraint, Column, DateTime, ForeignKey, Index, Integer, JSON, String, func,
)

from app.db.database import Base

LOGIN = "login"
LOGIN_FAILURE = "login_failure"
EMAIL_CHANGE = "email_change"


class ClientLoginCode(Base):
    __tablename__ = "client_login_codes"

    id = Column(Integer, primary_key=True)
    purpose = Column(String(20), nullable=False)

    # The browser holds challenge_id between steps.
    challenge_id = Column(String(64), nullable=False, index=True)

    # login: the portal accounts this email + password opened (ids, re-checked later)
    client_ids = Column(JSON, nullable=True)

    # email_change: whose address is changing, and in which agency
    tenant_id = Column(Integer, ForeignKey("tenants.id", ondelete="CASCADE"), nullable=True)
    client_id = Column(Integer, ForeignKey("clients.id", ondelete="CASCADE"), nullable=True)

    email = Column(String(255), nullable=False, index=True)
    code_hash = Column(String(64), nullable=False)
    attempts = Column(Integer, nullable=False, default=0, server_default="0")
    expires_at = Column(DateTime(timezone=True), nullable=False)
    consumed_at = Column(DateTime(timezone=True), nullable=True)

    # login: short-lived pass issued once the code is proven (or the device is remembered)
    ticket_hash = Column(String(64), nullable=True, unique=True)
    ticket_expires_at = Column(DateTime(timezone=True), nullable=True)

    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())

    __table_args__ = (
        CheckConstraint(
            "purpose IN ('login', 'login_failure', 'email_change')", name="ck_client_login_codes_purpose"
        ),
        CheckConstraint(
            "(purpose IN ('login', 'login_failure') AND tenant_id IS NULL AND client_id IS NULL)"
            " OR (purpose = 'email_change' AND tenant_id IS NOT NULL AND client_id IS NOT NULL)",
            name="ck_client_login_codes_scope",
        ),
        Index("ix_client_login_codes_created", "created_at"),
    )


class ClientTrustedDevice(Base):
    __tablename__ = "client_trusted_devices"

    id = Column(Integer, primary_key=True)
    token_hash = Column(String(64), nullable=False, unique=True)
    email = Column(String(255), nullable=False, index=True)
    # Keyed hash of the accounts and their password hashes when the code was
    # proven: a password change (or a new account) asks for a code again.
    account_marker = Column(String(64), nullable=False)
    expires_at = Column(DateTime(timezone=True), nullable=False)
    last_used_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
