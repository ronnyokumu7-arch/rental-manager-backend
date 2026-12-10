import enum

from sqlalchemy import (
    Column,
    Date,
    Enum,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import relationship

from app.db.database import AuditMixin, Base


class InvestorLedgerType(str, enum.Enum):
    revenue_share = "revenue_share"
    maintenance_deduction = "maintenance_deduction"
    payout = "payout"


class InvestorLedgerStatus(str, enum.Enum):
    pending = "pending"
    cleared = "cleared"
    paid = "paid"


class InvestorLedgerEntry(Base, AuditMixin):
    __tablename__ = "investor_ledger_entries"

    id = Column(Integer, primary_key=True, index=True)
    tenant_id = Column(Integer, ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False)
    investor_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    vehicle_id = Column(Integer, ForeignKey("vehicles.id", ondelete="SET NULL"), nullable=True)
    booking_id = Column(Integer, ForeignKey("bookings.id", ondelete="SET NULL"), nullable=True)
    contract_id = Column(
        Integer, ForeignKey("investor_contracts.id", ondelete="SET NULL"), nullable=True
    )
    transaction_type = Column(
        Enum(InvestorLedgerType, name="investorledgertype"), nullable=False
    )
    amount = Column(Numeric(12, 2), nullable=False)
    currency_code = Column(String(3), nullable=False, default="KES", server_default="KES")
    status = Column(
        Enum(InvestorLedgerStatus, name="investorledgerstatus"),
        nullable=False,
        default=InvestorLedgerStatus.cleared,
        server_default=InvestorLedgerStatus.cleared.value,
    )
    description = Column(Text, nullable=False)
    period_start = Column(Date, nullable=True)
    vehicle = relationship("Vehicle")

    __table_args__ = (
        UniqueConstraint(
            "tenant_id", "booking_id", "period_start",
            name="uq_investor_ledger_booking_period",
        ),
        UniqueConstraint(
            "tenant_id", "contract_id", "period_start",
            name="uq_investor_ledger_contract_period",
        ),
        Index("ix_investor_ledger_tenant_investor_date", "tenant_id", "investor_id", "created_at"),
        Index("ix_investor_ledger_vehicle", "vehicle_id", "created_at"),
    )
