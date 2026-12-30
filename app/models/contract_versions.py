"""Earlier signed versions of a booking contract.

When a booking's dates change after the client signed, what they signed is kept
here exactly (dates, days, price, their signature) and the contract goes back
for signing as the next version. Nothing here is ever edited or deleted.
"""
from sqlalchemy import JSON, Column, DateTime, ForeignKey, Index, Integer, Numeric, String, UniqueConstraint

from app.db.database import AuditMixin, Base


class ContractVersion(Base, AuditMixin):
    __tablename__ = "contract_versions"

    id = Column(Integer, primary_key=True, index=True)
    tenant_id = Column(Integer, ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False)
    contract_id = Column(Integer, ForeignKey("contracts.id", ondelete="CASCADE"), nullable=False)
    booking_id = Column(Integer, ForeignKey("bookings.id", ondelete="CASCADE"), nullable=False)
    version = Column(Integer, nullable=False)

    # The booking as the client signed it.
    pickup_at = Column(DateTime(timezone=True), nullable=True)
    return_at = Column(DateTime(timezone=True), nullable=True)
    billable_days = Column(Integer, nullable=True)
    daily_rate = Column(Numeric(12, 2), nullable=True)
    total_amount = Column(Numeric(12, 2), nullable=True)
    currency_code = Column(String(3), nullable=False, default="KES", server_default="KES")

    # Their signature on that version.
    signature_image_path = Column(String(500), nullable=True)
    client_signed_at = Column(DateTime(timezone=True), nullable=True)
    # The deposit and insurance terms that version was signed with.
    signed_terms = Column(JSON, nullable=True)
    # The clause wording that version was signed with (app.services.contract_clauses).
    signed_clauses = Column(JSON(none_as_null=True), nullable=True)  # None is stored as NULL
    # The template that version was signed on, and how (empty = Classic 1).
    template = Column(String(40), nullable=True)
    template_source = Column(String(20), nullable=True)

    # Why it was replaced, in plain words ("Return moved from 15 Jul to 13 Jul").
    reason = Column(String(300), nullable=True)
    replaced_by = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)

    __table_args__ = (
        UniqueConstraint("contract_id", "version", name="uq_contract_versions_contract_version"),
        Index("ix_contract_versions_tenant_contract", "tenant_id", "contract_id"),
    )
