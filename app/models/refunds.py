"""Money the agency paid back to a client, or decided to keep.

A refund is its own record: the client's original payment is never edited or
deleted. Each row is one of:
  - kind "paid": money paid back (M-Pesa, bank, cash...);
  - kind "kept": the agency decided NOT to give back (part of) what the client
    overpaid, e.g. no refund for a shortened trip as agreed with the client.
    No money moves; it just stops counting as owed back.
Refunds are never enforced: only what the agency chooses shows as owed back.
A row recorded by mistake is undone by marking it void (with a reason).

What is still owed back is never stored: it is worked out from the booking's
invoices, payments and refunds (see app/services/booking_money.py), so it can't
drift out of step.
"""
import enum

from sqlalchemy import CheckConstraint, Column, DateTime, Enum, ForeignKey, Index, Integer, Numeric, String
from sqlalchemy.orm import relationship

from app.db.database import AuditMixin, Base
from app.models.payments import PaymentMethod


class RefundKind(str, enum.Enum):
    paid = "paid"    # money went back to the client
    kept = "kept"    # the agency kept it (no refund), by decision


class RefundStatus(str, enum.Enum):
    completed = "completed"
    void = "void"


class Refund(Base, AuditMixin):
    __tablename__ = "refunds"

    id = Column(Integer, primary_key=True, index=True)
    tenant_id = Column(Integer, ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False)
    booking_id = Column(Integer, ForeignKey("bookings.id", ondelete="SET NULL"), nullable=True)

    amount = Column(Numeric(12, 2), nullable=False)
    currency_code = Column(String(3), nullable=False, default="KES", server_default="KES")
    # Same list of ways as payments (stored as text, so new ways need no migration).
    kind = Column(
        Enum(RefundKind, native_enum=False, length=10),
        nullable=False,
        default=RefundKind.paid,
        server_default=RefundKind.paid.value,
    )
    # How it was paid back (none for "kept").
    method = Column(Enum(PaymentMethod, native_enum=False, length=20), nullable=True)
    reference = Column(String(100), nullable=True)
    # Why the money went back, in plain words ("Client paid more than the booking costs").
    reason = Column(String(300), nullable=True)
    status = Column(
        Enum(RefundStatus, native_enum=False, length=20),
        nullable=False,
        default=RefundStatus.completed,
        server_default=RefundStatus.completed.value,
    )

    paid_at = Column(DateTime(timezone=True), nullable=False)
    recorded_by = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)

    voided_at = Column(DateTime(timezone=True), nullable=True)
    voided_by = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    void_reason = Column(String(300), nullable=True)

    booking = relationship("Booking", foreign_keys=[booking_id])

    __table_args__ = (
        CheckConstraint("amount > 0", name="ck_refunds_amount_positive"),
        CheckConstraint("kind = 'kept' OR method IS NOT NULL", name="ck_refunds_paid_has_method"),
        Index("ix_refunds_tenant_booking", "tenant_id", "booking_id"),
        Index("ix_refunds_tenant_status_paid", "tenant_id", "status", "paid_at"),
    )
