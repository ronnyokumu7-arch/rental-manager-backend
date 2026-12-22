"""Sign-in history for agency staff, shown on My Profile.

One row per sign-in, and per wrong password or code on a real account. Rules
and the shared reader/writer: app/services/sign_in_history.py.
"""
from sqlalchemy import Column, DateTime, ForeignKey, Index, Integer, String, func

from app.db.database import Base


class UserSignIn(Base):
    __tablename__ = "user_sign_ins"

    id = Column(Integer, primary_key=True)
    # NULL for platform admins, who belong to no agency.
    tenant_id = Column(Integer, ForeignKey("tenants.id", ondelete="CASCADE"), nullable=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False)

    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    outcome = Column(String(20), nullable=False)  # signed_in | wrong_password | wrong_code
    method = Column(String(20), nullable=True)  # code | remembered (sign-ins only)
    label = Column(String(100), nullable=False)  # e.g. "Chrome on Windows"
    ip = Column(String(45), nullable=True)

    __table_args__ = (Index("ix_user_sign_ins_user_created", "user_id", "created_at"),)
