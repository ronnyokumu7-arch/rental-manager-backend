"""Devices a staff member chose to remember ("Remember me on this device").

A device here is one browser on one computer or phone: every tab of it is the
same device; a private window, another browser or cleared site data is a new
one. The browser keeps a random secret; only its SHA-256 hash is stored.

Like linked devices in a messaging app, a device drops off by itself after
7 days without use. At most MAX_REMEMBERED_DEVICES are active per person;
at the limit, the person removes one to remember a new one.
"""
from sqlalchemy import Column, DateTime, ForeignKey, Index, Integer, String, func

from app.db.database import Base


class UserDevice(Base):
    __tablename__ = "user_devices"

    id = Column(Integer, primary_key=True)
    # NULL for platform admins, who belong to no agency.
    tenant_id = Column(Integer, ForeignKey("tenants.id", ondelete="CASCADE"), nullable=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)

    token_hash = Column(String(64), nullable=False, unique=True)
    # Fingerprint of the email + password when remembered: changing either forgets the device.
    account_stamp = Column(String(32), nullable=False)

    label = Column(String(100), nullable=False)  # e.g. "Chrome on Windows"
    user_agent = Column(String(500), nullable=True)
    first_ip = Column(String(45), nullable=True)
    last_ip = Column(String(45), nullable=True)

    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    last_used_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    removed_at = Column(DateTime(timezone=True), nullable=True)
    removed_by_user_id = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)

    __table_args__ = (Index("ix_user_devices_user_active", "user_id", "removed_at"),)
