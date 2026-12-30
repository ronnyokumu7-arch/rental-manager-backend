"""The original of every signed contract version, exactly as it was signed.

Saved straight after signing (app/services/contract_originals.py): the PDF bytes in
private storage, their SHA-256 fingerprint, and the official seal code printed on
it. Rows are never edited or deleted by the app (the database allows only the
system to); a later version of the same booking makes this one expired, never
changed. When a printed copy and the original disagree, the original wins.
"""
from sqlalchemy import Column, DateTime, ForeignKey, Index, Integer, String, UniqueConstraint

from app.db.database import AuditMixin, Base


class ContractOriginal(Base, AuditMixin):
    __tablename__ = "contract_originals"

    id = Column(Integer, primary_key=True, index=True)
    tenant_id = Column(Integer, ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False)
    contract_id = Column(Integer, ForeignKey("contracts.id", ondelete="CASCADE"), nullable=False)
    booking_id = Column(Integer, ForeignKey("bookings.id", ondelete="CASCADE"), nullable=False)
    version = Column(Integer, nullable=False)

    seal_code = Column(String(14), nullable=False)       # XXXX-XXXX-XXXX, as printed
    sha256 = Column(String(64), nullable=False)          # of the PDF bytes
    file_url = Column(String(500), nullable=False)       # private storage (storage.py)
    size_bytes = Column(Integer, nullable=False)
    template = Column(String(40), nullable=True)
    signed_at = Column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        UniqueConstraint("contract_id", "version", name="uq_contract_originals_contract_version"),
        Index("ix_contract_originals_tenant_contract", "tenant_id", "contract_id"),
        Index("ix_contract_originals_seal", "contract_id", "seal_code"),
    )
