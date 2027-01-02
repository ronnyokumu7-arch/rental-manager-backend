"""Extra charges added when a car comes back: late return, fuel, damage, cleaning...

Each charge is its own record (what, how much, why, who). The booking's deposit
covers the charges first; anything above it goes on an "extras" invoice the
client pays like any other (see app/services/checkin.py). A charge added by
mistake is undone by marking it void, with a reason; it stays on record.

Client money only: partners never see these.
"""
import enum

from sqlalchemy import CheckConstraint, Column, DateTime, Enum, ForeignKey, Index, Integer, Numeric, String
from sqlalchemy.orm import relationship

from app.db.database import AuditMixin, Base


class ChargeKind(str, enum.Enum):
    late_return = "late_return"
    overtime = "overtime"      # a chauffeur's driver working past the agreed hours
    fuel = "fuel"
    damage = "damage"
    cleaning = "cleaning"
    tolls = "tolls"
    fine = "fine"
    other = "other"


CHARGE_LABELS = {
    ChargeKind.late_return.value: "Late return",
    ChargeKind.overtime.value: "Overtime",
    ChargeKind.fuel.value: "Fuel",
    ChargeKind.damage.value: "Damage",
    ChargeKind.cleaning.value: "Cleaning",
    ChargeKind.tolls.value: "Tolls & parking",
    ChargeKind.fine.value: "Traffic fine",
    ChargeKind.other.value: "Other",
}


class ChargeStatus(str, enum.Enum):
    active = "active"
    void = "void"


class BookingCharge(Base, AuditMixin):
    __tablename__ = "booking_charges"

    id = Column(Integer, primary_key=True, index=True)
    tenant_id = Column(Integer, ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False)
    booking_id = Column(Integer, ForeignKey("bookings.id", ondelete="CASCADE"), nullable=False)

    kind = Column(Enum(ChargeKind, native_enum=False, length=20), nullable=False)
    amount = Column(Numeric(12, 2), nullable=False)
    note = Column(String(300), nullable=True)
    status = Column(
        Enum(ChargeStatus, native_enum=False, length=10),
        nullable=False,
        default=ChargeStatus.active,
        server_default=ChargeStatus.active.value,
    )
    added_by = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)

    voided_at = Column(DateTime(timezone=True), nullable=True)
    voided_by = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    void_reason = Column(String(300), nullable=True)

    booking = relationship("Booking", foreign_keys=[booking_id])

    __table_args__ = (
        CheckConstraint("amount > 0", name="ck_booking_charges_amount_positive"),
        Index("ix_booking_charges_tenant_booking", "tenant_id", "booking_id"),
    )
