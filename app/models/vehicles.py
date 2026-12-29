import enum
from sqlalchemy import Boolean, CheckConstraint, Column, DateTime, Enum, ForeignKey, Integer, Numeric, String, Text, UniqueConstraint, Index, JSON
from sqlalchemy.orm import relationship
from app.db.database import Base, AuditMixin

class VehicleStatus(str, enum.Enum):
    """
    ✅ 5-state fleet lifecycle (awaiting_mileage removed — it caused stuck vehicles).
    """
    pending_activation = "pending_activation"
    available = "available"
    rented = "rented"
    maintenance = "maintenance"
    retired = "retired"

# Body types a car can have (stored as these keys; labels live in the frontend).
BODY_TYPES = (
    "hatchback", "sedan", "station_wagon", "mid_suv", "suv",
    "pickup", "van", "minibus", "coupe", "convertible",
)
MAX_SEATS = 60
# Gearbox and fuel (stored as these keys; labels live in the frontend). Optional.
TRANSMISSIONS = ("automatic", "manual")
FUEL_TYPES = ("petrol", "diesel", "hybrid", "electric")


class Vehicle(Base, AuditMixin):
    __tablename__ = "vehicles"
    
    id = Column(Integer, primary_key=True, index=True)
    tenant_id = Column(Integer, ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False)
    
    # The partner (vehicle owner) this car belongs to, if any.
    partner_id = Column(Integer, ForeignKey("partners.id", ondelete="RESTRICT"), nullable=True)
    
    # Core Identity
    make = Column(String(100), nullable=False)
    model = Column(String(100), nullable=False)
    year = Column(Integer, nullable=False)
    plate_number = Column(String(50), nullable=False)
    vin = Column(String(50), nullable=True)
    
    status = Column(
        Enum(VehicleStatus),
        nullable=False,
        default=VehicleStatus.pending_activation,
        server_default=VehicleStatus.pending_activation.value,
    )
    
    # Financial & Operational Metrics
    daily_rate = Column(Numeric(10, 2), nullable=False, default=0, server_default="0")
    # Security deposit a client pays for this car (0 = none). New bookings copy it.
    deposit_amount = Column(Numeric(10, 2), nullable=False, default=0, server_default="0")
    
    current_mileage = Column(Integer, nullable=False, default=0, server_default="0")
    next_service_km = Column(Integer, nullable=True)
    mileage_due = Column(Boolean, nullable=False, default=False, server_default="false")

    # ✅ MILESTONE 2: Airport Transfer Support
    supports_airport_transfer = Column(Boolean, nullable=False, default=False, server_default="false")
    airport_transfer_base_rate = Column(Numeric(10, 2), nullable=True)

    # ✅ MILESTONE 3: Wedding Car Hire Support
    supports_wedding_service = Column(Boolean, nullable=False, default=False, server_default="false")
    wedding_base_rate = Column(Numeric(10, 2), nullable=True)
    
    # Compliance & Documentation
    insurance_number = Column(String(100), nullable=True)
    insurance_expiry = Column(DateTime(timezone=True), nullable=True)
    insurance_doc = Column(String(500), nullable=True)
    # The car's own cover, shown in the contract's Insurance Excess clause (user 2026-12-24).
    insurance_company = Column(String(120), nullable=True)
    # "comprehensive" | "third_party_fire_theft" | "third_party_only" (app.services.contract_terms.COVERS)
    insurance_cover = Column(String(40), nullable=True)
    # Excess the renter pays per incident: a fixed amount, or a percentage of the
    # claim with excess_amount as its minimum. Both empty = no excess clause.
    excess_amount = Column(Numeric(12, 2), nullable=True)
    excess_percent = Column(Numeric(5, 2), nullable=True)
    registration_doc = Column(String(500), nullable=True)
    inspection_doc = Column(String(500), nullable=True)
    service_doc = Column(String(500), nullable=True)  # latest service record (optional)
    
    # Body type (one of BODY_TYPES) and seats. Required for new cars; older cars may not have them yet.
    body_type = Column(String(30), nullable=True)
    seats = Column(Integer, nullable=True)

    # ✅ NEW: Vehicle Features/Equipment List (JSON array of strings)
    # e.g., ["Spare Wheel", "Car Jack", "First Aid Kit", "Radio/Infotainment"]
    features = Column(JSON, nullable=True, default=list, server_default="[]")

    # Agency website (app/website): what customers see on the agency's own site.
    transmission = Column(String(20), nullable=True)   # one of TRANSMISSIONS
    fuel_type = Column(String(20), nullable=True)      # one of FUEL_TYPES
    # What the client pays for a whole month (empty = monthly hire not offered / ask).
    monthly_rate = Column(Numeric(12, 2), nullable=True)
    # What the client pays per day with one of the agency's drivers (empty = self-drive only).
    chauffeur_daily_rate = Column(Numeric(10, 2), nullable=True)
    # Listed on the agency's website. Off = never shown there, whatever else is true.
    show_on_website = Column(Boolean, nullable=False, default=True, server_default="true")
    
    # Lifecycle & Metadata
    notes = Column(Text, nullable=True)
    is_archived = Column(Boolean, nullable=False, default=False, server_default="false")
    archived_at = Column(DateTime(timezone=True), nullable=True)

    # Relationships
    tenant = relationship("Tenant", back_populates="vehicles", foreign_keys=[tenant_id])
    
    partner = relationship("Partner", foreign_keys=[partner_id])
    bookings = relationship("Booking", back_populates="vehicle")

    # ✅ CRITICAL INDEXES & CONSTRAINTS:
    __table_args__ = (
        UniqueConstraint("tenant_id", "plate_number", name="uq_tenant_plate"),
        UniqueConstraint("tenant_id", "vin", name="uq_tenant_vin"),
        CheckConstraint("year >= 1900", name="ck_vehicles_year_valid"),
        CheckConstraint("current_mileage >= 0", name="ck_vehicles_mileage_non_negative"),
        CheckConstraint("deposit_amount >= 0", name="ck_vehicles_deposit_non_negative"),
        CheckConstraint("monthly_rate IS NULL OR monthly_rate > 0", name="ck_vehicles_monthly_rate_positive"),
        CheckConstraint("chauffeur_daily_rate IS NULL OR chauffeur_daily_rate > 0", name="ck_vehicles_chauffeur_rate_positive"),
        CheckConstraint("transmission IS NULL OR transmission IN ('automatic', 'manual')", name="ck_vehicles_transmission_valid"),
        CheckConstraint("fuel_type IS NULL OR fuel_type IN ('petrol', 'diesel', 'hybrid', 'electric')", name="ck_vehicles_fuel_type_valid"),
        CheckConstraint("excess_amount IS NULL OR excess_amount >= 0", name="ck_vehicles_excess_amount_non_negative"),
        CheckConstraint("excess_percent IS NULL OR (excess_percent > 0 AND excess_percent <= 100)", name="ck_vehicles_excess_percent_range"),
        CheckConstraint("(supports_airport_transfer = false) OR (airport_transfer_base_rate > 0)", name="ck_vehicles_airport_transfer_base_rate_non_negative"),
        CheckConstraint("(supports_wedding_service = false) OR (wedding_base_rate > 0)", name="ck_vehicles_wedding_base_rate_non_negative"),
        Index("ix_vehicles_tenant_archived_created", "tenant_id", "is_archived", "created_at"),
        Index("ix_vehicles_tenant_partner", "tenant_id", "partner_id"),
        Index("ix_vehicles_tenant_archived_date", "tenant_id", "is_archived", "archived_at"),
        Index("ix_vehicles_tenant_status", "tenant_id", "status"),
        Index("ix_vehicles_tenant_insurance_expiry", "tenant_id", "insurance_expiry"),
        Index("ix_vehicles_tenant_id", "tenant_id", "id"),
        Index("ix_vehicles_tenant_mileage_due", "tenant_id", "mileage_due"),
        Index("ix_vehicles_tenant_airport_transfer", "tenant_id", "supports_airport_transfer"),
        Index("ix_vehicles_tenant_wedding_service", "tenant_id", "supports_wedding_service"),
    )
