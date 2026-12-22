# app/models/client_login_code.py
"""
✅ One-time email codes for the client portal.

Two uses, one table:
  * purpose='login' — the shared login link (/client/login). A client types
    their phone or ID number, we email a code to every address on their
    portal accounts. Proving one address shows ONLY the agencies whose record
    has that identifier AND that address. No agency (tenant_id NULL): these
    rows are visible to the system context only.
  * purpose='email_change' — a logged-in client confirms a new email address
    before it is saved. Scoped to the client's agency (tenant_id set).

Codes and login passes (tickets) are stored only as keyed hashes.
"""
from sqlalchemy import (
    CheckConstraint, Column, DateTime, ForeignKey, Index, Integer, JSON, String, func,
)

from app.db.database import Base

LOGIN = "login"
EMAIL_CHANGE = "email_change"


class ClientLoginCode(Base):
    __tablename__ = "client_login_codes"

    id = Column(Integer, primary_key=True)
    purpose = Column(String(20), nullable=False)

    # The browser holds challenge_id between steps. One login challenge can
    # have several rows: one per email address on the person's accounts.
    challenge_id = Column(String(64), nullable=False, index=True)

    # Keyed hash of the normalised phone/ID (login only): send limits.
    identifier_key = Column(String(64), nullable=True, index=True)

    # login: the portal accounts this address may open (ids, re-checked later)
    client_ids = Column(JSON, nullable=True)

    # email_change: whose address is changing, and in which agency
    tenant_id = Column(Integer, ForeignKey("tenants.id", ondelete="CASCADE"), nullable=True)
    client_id = Column(Integer, ForeignKey("clients.id", ondelete="CASCADE"), nullable=True)

    email = Column(String(255), nullable=False, index=True)
    code_hash = Column(String(64), nullable=False)
    attempts = Column(Integer, nullable=False, default=0, server_default="0")
    expires_at = Column(DateTime(timezone=True), nullable=False)
    consumed_at = Column(DateTime(timezone=True), nullable=True)

    # login: short-lived pass issued once the code is proven
    ticket_hash = Column(String(64), nullable=True, unique=True)
    ticket_expires_at = Column(DateTime(timezone=True), nullable=True)
    ticket_attempts = Column(Integer, nullable=False, default=0, server_default="0")

    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())

    __table_args__ = (
        CheckConstraint(
            "purpose IN ('login', 'email_change')", name="ck_client_login_codes_purpose"
        ),
        CheckConstraint(
            "(purpose = 'login' AND tenant_id IS NULL AND client_id IS NULL)"
            " OR (purpose = 'email_change' AND tenant_id IS NOT NULL AND client_id IS NOT NULL)",
            name="ck_client_login_codes_scope",
        ),
        Index("ix_client_login_codes_created", "created_at"),
    )
