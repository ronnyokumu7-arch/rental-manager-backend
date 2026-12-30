"""The first print of each receipt, kept (app/services/receipt_originals.py).

kind "payment": one received payment's receipt (payment_id set).
kind "paid": the paid invoice, printed as a receipt (payment_id empty).
"""
from sqlalchemy import Column, DateTime, ForeignKey, Index, Integer, Numeric, String, UniqueConstraint

from app.db.database import AuditMixin, Base


class ReceiptOriginal(Base, AuditMixin):
    __tablename__ = "receipt_originals"

    id = Column(Integer, primary_key=True, index=True)
    tenant_id = Column(Integer, ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False)
    invoice_id = Column(Integer, ForeignKey("invoices.id", ondelete="CASCADE"), nullable=False)
    payment_id = Column(Integer, ForeignKey("payments.id", ondelete="SET NULL"), nullable=True)
    kind = Column(String(10), nullable=False)
    receipt_no = Column(String(40), nullable=False)
    seal_code = Column(String(14), nullable=False)
    amount = Column(Numeric(12, 2), nullable=False)
    currency_code = Column(String(3), nullable=False, default="KES", server_default="KES")
    issued_at = Column(DateTime(timezone=True), nullable=True)
    sha256 = Column(String(64), nullable=False)
    file_url = Column(String(500), nullable=False)
    size_bytes = Column(Integer, nullable=False)

    __table_args__ = (
        UniqueConstraint("invoice_id", "seal_code", name="uq_receipt_originals_invoice_seal"),
        Index("ix_receipt_originals_tenant_invoice", "tenant_id", "invoice_id"),
        Index("ix_receipt_originals_payment", "payment_id"),
    )
