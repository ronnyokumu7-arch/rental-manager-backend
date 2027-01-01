"""Share links: one per car, and one catalogue link per agency."""
from sqlalchemy import Boolean, Column, DateTime, ForeignKey, Index, Integer, String, func, text

from app.db.database import Base


class CarShareLink(Base):
    """The public link to one car's page.

    The code is random and unguessable; it is the only thing in the link (no
    agency, car or photo numbers). Making a new link revokes the old one, and the
    old page stops working at once.

    Row security: agency isolation like every tenant table, plus one narrow read
    for visitors: the row whose code equals the code the visitor sent
    (app.public_token). Nothing else is readable with it.
    """

    __tablename__ = "car_share_links"

    id = Column(Integer, primary_key=True)
    tenant_id = Column(Integer, ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False)
    vehicle_id = Column(Integer, ForeignKey("vehicles.id", ondelete="CASCADE"), nullable=False)
    code = Column(String(32), nullable=False, unique=True)
    # "Ask for price": the page shows no prices, only a button to ask.
    hide_price = Column(Boolean, nullable=False, default=False, server_default=text("false"))
    created_by = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    revoked_at = Column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        Index("ix_car_share_links_tenant_vehicle", "tenant_id", "vehicle_id"),
        # At most one live link per car.
        Index(
            "uq_car_share_links_live_vehicle",
            "vehicle_id",
            unique=True,
            postgresql_where=text("revoked_at IS NULL"),
        ),
    )


class CatalogueLink(Base):
    """The public link to an agency's catalogue: every car it may share, one card each.

    Same rules as CarShareLink: a random code is the only thing in the link, one
    live link per agency, a new link revokes the old one, and visitors can read
    only the row whose code they sent (app.public_token).
    """

    __tablename__ = "catalogue_links"

    id = Column(Integer, primary_key=True)
    tenant_id = Column(Integer, ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False)
    code = Column(String(32), nullable=False, unique=True)
    created_by = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    revoked_at = Column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        Index(
            "uq_catalogue_links_live_tenant",
            "tenant_id",
            unique=True,
            postgresql_where=text("revoked_at IS NULL"),
        ),
    )
