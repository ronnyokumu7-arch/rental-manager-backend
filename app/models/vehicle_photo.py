"""Photos of an agency's car, shown on the car's page and in the fleet.

Up to MAX_VEHICLE_PHOTOS per car. The photo at position 0 is the cover.
Files live in the agency's "vehicle" folder; rows are visible only inside
the agency (row-level security), like the car itself.
"""
from sqlalchemy import Column, DateTime, ForeignKey, Index, Integer, String, func

from app.db.database import Base

# The user's rule (2026-12-30): 4 per car. Cars that had more keep them until
# the agency removes some; no more can be added until then.
MAX_VEHICLE_PHOTOS = 4


class VehiclePhoto(Base):
    __tablename__ = "vehicle_photos"

    id = Column(Integer, primary_key=True)
    tenant_id = Column(Integer, ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False, index=True)
    vehicle_id = Column(Integer, ForeignKey("vehicles.id", ondelete="CASCADE"), nullable=False)
    url = Column(String(500), nullable=False)
    position = Column(Integer, nullable=False, default=0, server_default="0")
    uploaded_by_user_id = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())

    __table_args__ = (Index("ix_vehicle_photos_vehicle_position", "vehicle_id", "position"),)
