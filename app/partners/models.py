"""Partner module data model.

Partners (vehicle owners) are suppliers, not agency staff: they have their own
accounts, login and notifications and are never rows in ``users``.

``partner_trips`` is the module's own copy of the facts it needs about trips on
partner cars. It holds no client details and no client pricing, so partners
can read it directly under RLS without any access to ``bookings``.
"""
import enum

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Column,
    Date,
    DateTime,
    Enum,
    ForeignKey,
    Index,
    Integer,
    JSON,
    Numeric,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.orm import relationship

from app.core.phone import standard_phone_fields
from app.core.standard_text import person_name_fields, standard_email_fields
from app.db.database import AuditMixin, Base


class Partner(Base, AuditMixin):
    __tablename__ = "partners"
    _phones = standard_phone_fields("phone_number", "mpesa_phone")
    _emails = standard_email_fields("email")
    _people = person_name_fields("full_name")

    id = Column(Integer, primary_key=True)
    # One agency per partner for now. The marketplace (v2/v3) replaces this with
    # a partner_agency_links table; nothing else about the identity changes.
    tenant_id = Column(Integer, ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False, index=True)

    full_name = Column(String(255), nullable=False)
    # Globally unique, case-insensitive (unique index on lower(email)).
    email = Column(String(255), nullable=False)
    phone_number = Column(String(30), nullable=True)
    avatar_url = Column(String(500), nullable=True)
    password_hash = Column(String(255), nullable=True)
    password_changed_at = Column(DateTime(timezone=True), nullable=True)

    mpesa_phone = Column(String(50), nullable=True)
    bank_name = Column(String(100), nullable=True)
    bank_account_number = Column(String(100), nullable=True)
    bank_account_name = Column(String(100), nullable=True)

    id_number = Column(String(50), nullable=True)
    id_image_url = Column(String(500), nullable=True)
    email_verified = Column(Boolean, nullable=False, default=False, server_default="false")

    is_active = Column(Boolean, nullable=False, default=True, server_default="true")
    is_suspended = Column(Boolean, nullable=False, default=False, server_default="false")
    suspension_reason = Column(String(500), nullable=True)
    failed_login_attempts = Column(Integer, nullable=False, default=0, server_default="0")
    account_locked_until = Column(DateTime(timezone=True), nullable=True)
    last_login_at = Column(DateTime(timezone=True), nullable=True)

    # Only a hash of the invite token is stored.
    invite_token_hash = Column(String(128), nullable=True)
    invite_expires_at = Column(DateTime(timezone=True), nullable=True)
    # Only a hash of the password-reset token is stored.
    password_reset_token_hash = Column(String(128), nullable=True)
    password_reset_expires_at = Column(DateTime(timezone=True), nullable=True)

    tenant = relationship("Tenant", foreign_keys=[tenant_id])

    __table_args__ = (
        Index("uq_partners_email_lower", func.lower(email), unique=True),
        UniqueConstraint("invite_token_hash", name="uq_partners_invite_token_hash"),
        UniqueConstraint("password_reset_token_hash", name="uq_partners_password_reset_token_hash"),
        # Login finds accounts through RLS by exact email, so emails must be stored lowercase.
        CheckConstraint("email = lower(email)", name="ck_partners_email_lowercase"),
        CheckConstraint("failed_login_attempts >= 0", name="ck_partners_failed_logins_non_negative"),
    )


class PartnerRefreshToken(Base):
    __tablename__ = "partner_refresh_tokens"

    id = Column(Integer, primary_key=True)
    tenant_id = Column(Integer, ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False)
    partner_id = Column(Integer, ForeignKey("partners.id", ondelete="CASCADE"), nullable=False)
    token_hash = Column(String(255), nullable=False)
    expires_at = Column(DateTime(timezone=True), nullable=False)
    revoked = Column(Boolean, nullable=False, default=False, server_default="false")
    revoked_at = Column(DateTime(timezone=True), nullable=True)
    # Set ONLY when the token was revoked because it was rotated. The race grace
    # window applies to rotated tokens alone, never to logout or theft revocation.
    rotated_at = Column(DateTime(timezone=True), nullable=True)
    user_agent = Column(String(500), nullable=True)
    ip_address = Column(String(45), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    # The remembered device this session was started on; removing it ends the session.
    device_id = Column(Integer, ForeignKey("partner_devices.id", ondelete="SET NULL"), nullable=True)
    # The same random key on every token of one sign-in (kept on renewal).
    # Access tokens carry it as "sid", so ending the sign-in ends them at once.
    session_key = Column(String(64), nullable=True, index=True)

    __table_args__ = (
        UniqueConstraint("token_hash", name="uq_partner_refresh_tokens_hash"),
        CheckConstraint("expires_at > created_at", name="ck_partner_refresh_tokens_valid_expiry"),
        Index("ix_partner_refresh_tokens_partner_active", "partner_id", "revoked", "expires_at"),
    )


class PartnerDevice(Base):
    """A browser a partner chose to remember (same rules as agency staff:
    app/services/remembered_devices.py). Only the partner and the system see it."""

    __tablename__ = "partner_devices"

    id = Column(Integer, primary_key=True)
    tenant_id = Column(Integer, ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False)
    partner_id = Column(Integer, ForeignKey("partners.id", ondelete="CASCADE"), nullable=False)
    token_hash = Column(String(64), nullable=False, unique=True)
    account_stamp = Column(String(32), nullable=False)
    label = Column(String(100), nullable=False)
    user_agent = Column(String(500), nullable=True)
    first_ip = Column(String(45), nullable=True)
    last_ip = Column(String(45), nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    last_used_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    removed_at = Column(DateTime(timezone=True), nullable=True)

    __table_args__ = (Index("ix_partner_devices_partner_active", "partner_id", "removed_at"),)


class PartnerSignIn(Base):
    """A partner's sign-in, or a wrong password or code on their account
    (app/services/sign_in_history.py). Only the partner and the system see it."""

    __tablename__ = "partner_sign_ins"

    id = Column(Integer, primary_key=True)
    tenant_id = Column(Integer, ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False)
    partner_id = Column(Integer, ForeignKey("partners.id", ondelete="CASCADE"), nullable=False)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    outcome = Column(String(20), nullable=False)
    method = Column(String(20), nullable=True)
    label = Column(String(100), nullable=False)
    ip = Column(String(45), nullable=True)

    __table_args__ = (Index("ix_partner_sign_ins_partner_created", "partner_id", "created_at"),)


class PartnerNotification(Base):
    __tablename__ = "partner_notifications"

    id = Column(Integer, primary_key=True)
    tenant_id = Column(Integer, ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False)
    partner_id = Column(Integer, ForeignKey("partners.id", ondelete="CASCADE"), nullable=False)
    type = Column(String(50), nullable=False)
    title = Column(String(255), nullable=False)
    message = Column(Text, nullable=False)
    action_url = Column(String(500), nullable=True)
    is_read = Column(Boolean, nullable=False, default=False, server_default="false")
    read_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    __table_args__ = (
        Index(
            "ix_partner_notifications_partner_unread",
            "tenant_id", "partner_id", "is_read", "created_at",
        ),
    )


class PartnerTripStatus(str, enum.Enum):
    active = "active"
    completed = "completed"
    cancelled = "cancelled"


class PartnerTrip(Base, AuditMixin):
    __tablename__ = "partner_trips"

    id = Column(Integer, primary_key=True)
    tenant_id = Column(Integer, ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False)
    partner_id = Column(Integer, ForeignKey("partners.id", ondelete="RESTRICT"), nullable=False)
    vehicle_id = Column(Integer, ForeignKey("vehicles.id", ondelete="SET NULL"), nullable=True)
    # Kept when a booking is deleted so the partner's earnings history survives.
    booking_id = Column(Integer, ForeignKey("bookings.id", ondelete="SET NULL"), nullable=True)

    status = Column(
        Enum(PartnerTripStatus, name="partnertripstatus"),
        nullable=False,
        default=PartnerTripStatus.active,
        server_default=PartnerTripStatus.active.value,
    )
    started_at = Column(DateTime(timezone=True), nullable=False)
    ended_at = Column(DateTime(timezone=True), nullable=True)
    scheduled_return_at = Column(DateTime(timezone=True), nullable=True)
    destination = Column(String(255), nullable=True)

    # Partner's rate, frozen when the trip started.
    rate = Column(Numeric(10, 2), nullable=True)
    rate_type = Column(String(20), nullable=True)

    # Why the agency ended the trip early (copied from the booking); None when
    # it ended normally. "vehicle_fault" changes how the last day earns.
    end_reason = Column(String(30), nullable=True)

    __table_args__ = (
        UniqueConstraint("tenant_id", "booking_id", name="uq_partner_trips_tenant_booking"),
        CheckConstraint("ended_at IS NULL OR ended_at >= started_at", name="ck_partner_trips_end_after_start"),
        CheckConstraint("(status = 'active') = (ended_at IS NULL)", name="ck_partner_trips_status_matches_end"),
        CheckConstraint("rate IS NULL OR rate >= 0", name="ck_partner_trips_rate_non_negative"),
        CheckConstraint(
            "end_reason IS NULL OR end_reason IN "
            "('vehicle_change', 'client_ended_early', 'vehicle_fault', 'other')",
            name="ck_partner_trips_end_reason",
        ),
        Index("ix_partner_trips_tenant_partner_started", "tenant_id", "partner_id", "started_at"),
        Index("ix_partner_trips_vehicle_started", "vehicle_id", "started_at"),
        Index(
            "uq_partner_trips_one_active_per_vehicle",
            "vehicle_id",
            unique=True,
            postgresql_where=text("status = 'active'"),
        ),
    )


class PartnerLedgerEntryType(str, enum.Enum):
    earning = "earning"
    deduction = "deduction"
    payout = "payout"


class PartnerLedgerEntry(Base, AuditMixin):
    """Append-only money record. Corrections are new entries, never edits."""

    __tablename__ = "partner_ledger_entries"

    id = Column(Integer, primary_key=True)
    tenant_id = Column(Integer, ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False)
    partner_id = Column(Integer, ForeignKey("partners.id", ondelete="RESTRICT"), nullable=False)
    vehicle_id = Column(Integer, ForeignKey("vehicles.id", ondelete="SET NULL"), nullable=True)
    trip_id = Column(Integer, ForeignKey("partner_trips.id", ondelete="RESTRICT"), nullable=True)
    entry_type = Column(Enum(PartnerLedgerEntryType, name="partnerledgerentrytype"), nullable=False)
    amount = Column(Numeric(12, 2), nullable=False)
    currency_code = Column(String(3), nullable=False, default="KES", server_default="KES")
    day_index = Column(Integer, nullable=True)
    # Earnings: the local date the 24-hour block started on.
    # Payouts and deductions: the first day of the payout cycle they belong to.
    period_date = Column(Date, nullable=True)
    description = Column(Text, nullable=False)

    # Payouts only: how the money was sent and its reference (e.g. M-Pesa code).
    payout_method = Column(String(20), nullable=True)
    payout_reference = Column(String(100), nullable=True)

    # A correction is a new entry of the same type pointing at the entry it
    # cancels; the pair nets to zero. Entries are never edited or deleted.
    reverses_entry_id = Column(
        Integer, ForeignKey("partner_ledger_entries.id", ondelete="RESTRICT"), nullable=True
    )
    # Monthly-rate earnings and personal-use charges: one row per car per day per type (app.partners.monthly).
    assignment_id = Column(Integer, nullable=True)

    __table_args__ = (
        UniqueConstraint("trip_id", "day_index", name="uq_partner_ledger_trip_day"),
        UniqueConstraint("reverses_entry_id", name="uq_partner_ledger_reverses_once"),
        CheckConstraint("amount > 0", name="ck_partner_ledger_amount_positive"),
        CheckConstraint(
            "entry_type <> 'earning' OR reverses_entry_id IS NOT NULL"
            " OR (trip_id IS NOT NULL AND day_index >= 1 AND period_date IS NOT NULL)",
            name="ck_partner_ledger_earning_has_trip_day",
        ),
        CheckConstraint(
            "entry_type = 'earning' OR period_date IS NOT NULL",
            name="ck_partner_ledger_cycle_required",
        ),
        CheckConstraint(
            "reverses_entry_id IS NULL OR (trip_id IS NULL AND day_index IS NULL)",
            name="ck_partner_ledger_reversal_has_no_trip_day",
        ),
        CheckConstraint(
            "(payout_method IS NULL AND payout_reference IS NULL) OR entry_type = 'payout'",
            name="ck_partner_ledger_payout_fields_on_payouts",
        ),
        CheckConstraint(
            "payout_method IS NULL OR payout_method IN ('mpesa', 'bank', 'cash', 'other')",
            name="ck_partner_ledger_payout_method",
        ),
        Index("ix_partner_ledger_partner_period", "tenant_id", "partner_id", "period_date"),
        Index("ix_partner_ledger_tenant_partner_created", "tenant_id", "partner_id", "created_at"),
        Index("ix_partner_ledger_vehicle", "vehicle_id", "created_at"),
    )


class PartnerAgreementStatus(str, enum.Enum):
    active = "active"
    ended = "ended"


class PartnerAgreement(Base, AuditMixin):
    """The live partnership between an agency and a partner.

    ``starts_on`` is the day the partnership went live. It anchors the payout
    calendar: each payout cycle starts on that day of the month (clamped to
    the month's last day in shorter months). ``payout_day`` lets an agency
    choose a different payday later; when NULL the start day is used.
    """

    __tablename__ = "partner_agreements"

    id = Column(Integer, primary_key=True)
    tenant_id = Column(Integer, ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False)
    partner_id = Column(Integer, ForeignKey("partners.id", ondelete="RESTRICT"), nullable=False)
    status = Column(
        Enum(PartnerAgreementStatus, name="partneragreementstatus"),
        nullable=False,
        default=PartnerAgreementStatus.active,
        server_default=PartnerAgreementStatus.active.value,
    )
    starts_on = Column(Date, nullable=False)
    ended_on = Column(Date, nullable=True)
    payout_day = Column(Integer, nullable=True)
    document_url = Column(String(500), nullable=True)
    notes = Column(Text, nullable=True)
    end_reason = Column(String(500), nullable=True)
    activated_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    ended_at = Column(DateTime(timezone=True), nullable=True)
    ended_by = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    # Last day of the lease; NULL = open-ended (went live before leases existed). Renewal add-ons move it.
    lease_ends_on = Column(Date, nullable=True)
    # The last lease-end reminder sent (30 or 7 days before), so each goes out once.
    lease_reminded = Column(SmallInteger, nullable=True)

    __table_args__ = (
        CheckConstraint("ended_on IS NULL OR ended_on >= starts_on", name="ck_partner_agreements_end_after_start"),
        CheckConstraint("(status = 'ended') = (ended_on IS NOT NULL)", name="ck_partner_agreements_status_matches_end"),
        CheckConstraint("payout_day IS NULL OR payout_day BETWEEN 1 AND 31", name="ck_partner_agreements_payout_day"),
        Index("ix_partner_agreements_tenant_partner", "tenant_id", "partner_id"),
        Index(
            "uq_partner_agreements_one_active",
            "partner_id",
            unique=True,
            postgresql_where=text("status = 'active'"),
        ),
    )


RATE_TYPES = ("daily", "monthly")


class PartnerVehicleAssignment(Base, AuditMixin):
    """A car placed with the agency by a partner, at a daily or monthly partner rate.

    ``rate_type`` 'daily': earns ``daily_rate`` per trip day. 'monthly': ``daily_rate``
    holds the monthly amount, paid by the days the car is with the agency
    (app.partners.monthly), whether it worked or not.

    Rate changes close the current row and open a new one, so the history of
    who owned the car at which rate is never overwritten. ``vehicles.partner_id``
    mirrors the open row for fast lookups and the vehicle RLS grant.
    """

    __tablename__ = "partner_vehicle_assignments"

    id = Column(Integer, primary_key=True)
    tenant_id = Column(Integer, ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False)
    partner_id = Column(Integer, ForeignKey("partners.id", ondelete="RESTRICT"), nullable=False)
    vehicle_id = Column(Integer, ForeignKey("vehicles.id", ondelete="RESTRICT"), nullable=False)
    # NULL while the car waits for the partnership contract to be signed; it earns nothing until then.
    agreement_id = Column(Integer, ForeignKey("partner_agreements.id", ondelete="RESTRICT"), nullable=True)
    daily_rate = Column(Numeric(10, 2), nullable=False)  # per day, or per month when rate_type is monthly
    rate_type = Column(String(10), nullable=False, default="daily", server_default="daily")
    # A new rate waiting for the partner to sign an add-on; the car earns at daily_rate until then.
    proposed_daily_rate = Column(Numeric(10, 2), nullable=True)
    proposed_rate_type = Column(String(10), nullable=True)
    # Monthly cars: first day they earn (the day they joined a signed partnership).
    earns_from = Column(Date, nullable=True)
    # Monthly cars: what each approved personal-use day costs the partner. NULL = 5% of the monthly pay.
    personal_rate = Column(Numeric(10, 2), nullable=True)
    proposed_personal_rate = Column(Numeric(10, 2), nullable=True)
    assigned_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    unassigned_at = Column(DateTime(timezone=True), nullable=True)
    unassigned_by = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)

    __table_args__ = (
        CheckConstraint("daily_rate > 0", name="ck_partner_assignments_rate_positive"),
        CheckConstraint(
            "unassigned_at IS NULL OR unassigned_at >= assigned_at",
            name="ck_partner_assignments_end_after_start",
        ),
        Index("ix_partner_assignments_tenant_partner", "tenant_id", "partner_id"),
        Index(
            "uq_partner_assignments_one_open_per_vehicle",
            "vehicle_id",
            unique=True,
            postgresql_where=text("unassigned_at IS NULL"),
        ),
    )



# Cross-agency guards live in the database only (migration 3c1f9a7d2b64):
# composite foreign keys on (id, tenant_id) stop any partner row from pointing
# at another agency's partner, car, agreement, trip or ledger entry. They are
# not declared here because a second foreign-key path to `partners` would make
# Vehicle.partner's join ambiguous.


class PartnerTimeOff(Base, AuditMixin):
    """A partner asks the agency to keep one of their cars free for some days.

    ``kind`` is 'personal' (the owner uses the car) or 'service' (servicing).
    Dates are whole local days, both inclusive. Only APPROVED time off blocks
    bookings. The partner may cancel a pending request; the agency approves,
    declines (with a note the partner sees) or cancels an approved one.
    """

    __tablename__ = "partner_time_off"

    id = Column(Integer, primary_key=True)
    tenant_id = Column(Integer, ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False)
    partner_id = Column(Integer, ForeignKey("partners.id", ondelete="RESTRICT"), nullable=False)
    vehicle_id = Column(Integer, ForeignKey("vehicles.id", ondelete="RESTRICT"), nullable=False)
    kind = Column(String(20), nullable=False)
    starts_on = Column(Date, nullable=False)
    ends_on = Column(Date, nullable=False)
    partner_note = Column(String(500), nullable=True)
    status = Column(String(20), nullable=False, default="pending", server_default="pending")
    agency_note = Column(String(500), nullable=True)  # shown to the partner
    decided_at = Column(DateTime(timezone=True), nullable=True)
    decided_by = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)

    __table_args__ = (
        CheckConstraint("kind IN ('personal', 'service')", name="ck_partner_time_off_kind"),
        CheckConstraint(
            "status IN ('pending', 'approved', 'declined', 'cancelled')", name="ck_partner_time_off_status"
        ),
        CheckConstraint("ends_on >= starts_on", name="ck_partner_time_off_dates"),
        Index("ix_partner_time_off_vehicle_dates", "tenant_id", "vehicle_id", "status", "starts_on", "ends_on"),
        Index("ix_partner_time_off_partner", "tenant_id", "partner_id", "created_at"),
    )


CAR_SUBMISSION_STATUSES = ("draft", "submitted", "changes_requested", "approved", "declined", "withdrawn")


class PartnerCarSubmission(Base, AuditMixin):
    """A partner offers a new car to their agency.

    draft → submitted → (changes_requested → submitted …) → approved | declined.
    The partner may withdraw any time before a decision. Approving creates the
    fleet car (awaiting activation), links it to the partner at the agreed daily
    rate, and records it in ``vehicle_id``. Insurance and inspection documents
    are required, a service record is optional; logbooks are not collected.
    """

    __tablename__ = "partner_car_submissions"

    id = Column(Integer, primary_key=True)
    tenant_id = Column(Integer, ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False)
    partner_id = Column(Integer, ForeignKey("partners.id", ondelete="RESTRICT"), nullable=False)
    status = Column(String(20), nullable=False, default="draft", server_default="draft")

    make = Column(String(100), nullable=False)
    model = Column(String(100), nullable=False)
    year = Column(Integer, nullable=False)
    plate_number = Column(String(50), nullable=False)
    current_mileage = Column(Integer, nullable=True)  # as reported by the owner
    insurance_number = Column(String(100), nullable=True)
    insurance_expiry = Column(Date, nullable=True)
    insurance_doc = Column(String(500), nullable=True)
    inspection_doc = Column(String(500), nullable=True)
    service_doc = Column(String(500), nullable=True)  # optional
    next_service_km = Column(Integer, nullable=True)
    body_type = Column(String(30), nullable=True)  # one of app.models.vehicles.BODY_TYPES
    seats = Column(Integer, nullable=True)
    features = Column(JSON, nullable=False, default=list, server_default="[]")
    rate_type = Column(String(10), nullable=True)  # how the partner wants to be paid: daily | monthly
    partner_note = Column(String(500), nullable=True)

    agency_note = Column(String(500), nullable=True)  # shown to the partner
    submitted_at = Column(DateTime(timezone=True), nullable=True)
    decided_at = Column(DateTime(timezone=True), nullable=True)
    decided_by = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    vehicle_id = Column(Integer, ForeignKey("vehicles.id", ondelete="RESTRICT"), nullable=True)

    __table_args__ = (
        CheckConstraint(
            "status IN ('draft', 'submitted', 'changes_requested', 'approved', 'declined', 'withdrawn')",
            name="ck_partner_car_submissions_status",
        ),
        CheckConstraint("year >= 1900", name="ck_partner_car_submissions_year"),
        CheckConstraint("current_mileage IS NULL OR current_mileage >= 0", name="ck_partner_car_submissions_mileage"),
        CheckConstraint("next_service_km IS NULL OR next_service_km >= 0", name="ck_partner_car_submissions_next_service"),
        CheckConstraint("(status = 'approved') = (vehicle_id IS NOT NULL)", name="ck_partner_car_submissions_vehicle"),
        Index("ix_partner_car_submissions_partner", "tenant_id", "partner_id", "created_at"),
        Index("ix_partner_car_submissions_status", "tenant_id", "status"),
    )


class PartnerContractClause(Base, AuditMixin):
    """One clause of an agency's partner contract template.

    An agency with no rows uses the platform's default clauses
    (``app.partners.contract_terms.DEFAULT_CLAUSES``). Once the agency saves its
    own version, these rows ARE its template, in ``display_order``.
    ``clause_key`` names the default clause a row came from (NULL for the
    agency's own additions); ``is_active=False`` hides a clause.
    """

    __tablename__ = "partner_contract_clauses"

    id = Column(Integer, primary_key=True)
    tenant_id = Column(Integer, ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False)
    clause_key = Column(String(50), nullable=True)
    title = Column(String(200), nullable=False)
    content = Column(Text, nullable=False)
    display_order = Column(Integer, nullable=False)
    is_active = Column(Boolean, nullable=False, default=True, server_default="true")

    __table_args__ = (
        Index("ix_partner_contract_clauses_tenant", "tenant_id", "display_order"),
        Index(
            "uq_partner_contract_clauses_key",
            "tenant_id",
            "clause_key",
            unique=True,
            postgresql_where=text("clause_key IS NOT NULL"),
        ),
    )


class PartnerContract(Base, AuditMixin):
    """The signed (or to-be-signed) contract between an agency and a partner.

    Digital: sent → (changes_requested → sent …) → partner_signed → signed,
    or cancelled before it is signed. The partner signs first; the agency's
    countersignature makes it ``signed`` and starts (or confirms) the
    partnership. ``terms`` is the exact text both sides saw, frozen when sent,
    with ``terms_hash`` as its fingerprint.

    Paper: a copy both sides signed by hand, uploaded by the agency. It is
    ``signed`` from the start and ``document_url`` holds the scan.

    ``kind``: ``contract`` (the partnership contract), ``addendum`` (an add-on
    to a signed contract: new cars and new rates, signed the same way) or
    ``notice`` (a record for the partner, e.g. a car taken back; never signed by
    the partner). Add-ons and notices point at their contract via ``parent_id``.
    """

    __tablename__ = "partner_contracts"

    id = Column(Integer, primary_key=True)
    tenant_id = Column(Integer, ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False)
    partner_id = Column(Integer, ForeignKey("partners.id", ondelete="RESTRICT"), nullable=False)
    kind = Column(String(20), nullable=False, default="contract", server_default="contract")
    parent_id = Column(Integer, ForeignKey("partner_contracts.id", ondelete="RESTRICT"), nullable=True)
    method = Column(String(10), nullable=False)
    status = Column(String(20), nullable=False)
    starts_on = Column(Date, nullable=False)
    # Contracts and renewal add-ons: the lease period (1-12 months) and its last day.
    lease_months = Column(SmallInteger, nullable=True)
    ends_on = Column(Date, nullable=True)

    terms = Column(JSON, nullable=True)
    terms_hash = Column(String(64), nullable=True)
    # Each time the agency sends it again (e.g. after the partner's suggestions) the
    # version goes up; earlier versions are kept in partner_contract_versions.
    version = Column(SmallInteger, nullable=False, default=1, server_default="1")
    document_url = Column(String(500), nullable=True)
    sent_at = Column(DateTime(timezone=True), nullable=True)
    sent_by = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)

    partner_note = Column(String(1000), nullable=True)  # the partner's "please change" note
    changes_requested_at = Column(DateTime(timezone=True), nullable=True)

    partner_signed_at = Column(DateTime(timezone=True), nullable=True)
    partner_signer_name = Column(String(255), nullable=True)
    partner_signature_url = Column(String(500), nullable=True)
    partner_sign_ip = Column(String(64), nullable=True)

    agency_signed_at = Column(DateTime(timezone=True), nullable=True)
    agency_signed_by = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    agency_signer_name = Column(String(255), nullable=True)
    agency_signature_url = Column(String(500), nullable=True)

    agreement_id = Column(Integer, ForeignKey("partner_agreements.id", ondelete="RESTRICT"), nullable=True)
    cancelled_at = Column(DateTime(timezone=True), nullable=True)
    cancelled_by = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    cancel_reason = Column(String(500), nullable=True)

    __table_args__ = (
        CheckConstraint("method IN ('digital', 'paper')", name="ck_partner_contracts_method"),
        CheckConstraint("version >= 1", name="ck_partner_contracts_version"),
        CheckConstraint(
            "status IN ('sent', 'changes_requested', 'partner_signed', 'signed', 'cancelled')",
            name="ck_partner_contracts_status",
        ),
        CheckConstraint(
            "method = 'digital' OR (status = 'signed' AND document_url IS NOT NULL)",
            name="ck_partner_contracts_paper",
        ),
        CheckConstraint(
            "method = 'paper' OR (terms IS NOT NULL AND terms_hash IS NOT NULL)",
            name="ck_partner_contracts_digital_terms",
        ),
        CheckConstraint(
            "(status = 'signed') = (agreement_id IS NOT NULL)", name="ck_partner_contracts_signed_agreement"
        ),
        CheckConstraint(
            "method = 'paper' OR status NOT IN ('partner_signed', 'signed') OR partner_signed_at IS NOT NULL",
            name="ck_partner_contracts_partner_signed",
        ),
        CheckConstraint(
            "method = 'paper' OR status <> 'signed' OR agency_signed_at IS NOT NULL",
            name="ck_partner_contracts_agency_signed",
        ),
        Index("ix_partner_contracts_partner", "tenant_id", "partner_id", "created_at"),
        Index(
            "uq_partner_contracts_one_open",
            "partner_id",
            unique=True,
            postgresql_where=text("status IN ('sent', 'changes_requested', 'partner_signed')"),
        ),
    )


CLAUSE_CHANGE_ACTIONS = ("edit", "add", "remove")
CLAUSE_CHANGE_STATUSES = ("open", "accepted", "declined", "countered", "withdrawn")


class PartnerContractChange(Base, AuditMixin):
    """A suggested change to a contract's wording: edit, add or remove one section.

    Before signing, ``contract_id`` is the contract being agreed: the partner
    suggests, the agency accepts, declines or replies with its own wording
    (``countered``, pointing at its own change via ``replaced_by_id``), then sends
    the contract again; accepted changes go into the next version
    (``applied_version``). The agency's own changes are ``accepted`` at once.

    After signing, ``contract_id`` is the signed contract. Accepted changes wait
    for an add-on and apply once it is signed (``applied_in_id``).

    ``round`` is the contract version the suggestion was made on. ``old_*`` is a
    copy of the section as it read then, so both sides can compare.
    """

    __tablename__ = "partner_contract_changes"

    id = Column(Integer, primary_key=True)
    tenant_id = Column(Integer, ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False)
    partner_id = Column(Integer, ForeignKey("partners.id", ondelete="RESTRICT"), nullable=False)
    contract_id = Column(Integer, ForeignKey("partner_contracts.id", ondelete="RESTRICT"), nullable=False)
    proposed_by = Column(String(10), nullable=False)  # partner | agency
    action = Column(String(10), nullable=False)
    clause_ref = Column(String(60), nullable=True)
    old_title = Column(String(200), nullable=True)
    old_content = Column(Text, nullable=True)
    new_title = Column(String(200), nullable=True)
    new_content = Column(Text, nullable=True)
    reason = Column(String(1000), nullable=True)
    round = Column(SmallInteger, nullable=False, default=1, server_default="1")
    status = Column(String(12), nullable=False)
    answer = Column(String(1000), nullable=True)
    answered_by = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    answered_at = Column(DateTime(timezone=True), nullable=True)
    replaced_by_id = Column(Integer, ForeignKey("partner_contract_changes.id", ondelete="RESTRICT"), nullable=True)
    applied_version = Column(SmallInteger, nullable=True)
    applied_in_id = Column(Integer, ForeignKey("partner_contracts.id", ondelete="RESTRICT"), nullable=True)

    __table_args__ = (
        CheckConstraint("proposed_by IN ('partner', 'agency')", name="ck_partner_contract_changes_by"),
        CheckConstraint("action IN ('edit', 'add', 'remove')", name="ck_partner_contract_changes_action"),
        CheckConstraint(
            "status IN ('open', 'accepted', 'declined', 'countered', 'withdrawn')",
            name="ck_partner_contract_changes_status",
        ),
        CheckConstraint(
            "(action = 'add' AND clause_ref IS NULL AND new_title IS NOT NULL AND new_content IS NOT NULL)"
            " OR (action = 'edit' AND clause_ref IS NOT NULL AND old_title IS NOT NULL"
            "     AND new_title IS NOT NULL AND new_content IS NOT NULL)"
            " OR (action = 'remove' AND clause_ref IS NOT NULL AND old_title IS NOT NULL"
            "     AND new_title IS NULL AND new_content IS NULL)",
            name="ck_partner_contract_changes_shape",
        ),
        CheckConstraint(
            "proposed_by = 'partner' OR status IN ('accepted', 'withdrawn')",
            name="ck_partner_contract_changes_agency_status",
        ),
        CheckConstraint(
            "(status = 'countered') = (replaced_by_id IS NOT NULL)", name="ck_partner_contract_changes_countered"
        ),
        Index("ix_partner_contract_changes_contract", "tenant_id", "contract_id", "id"),
        Index("ix_partner_contract_changes_partner", "tenant_id", "partner_id", "status"),
    )


class PartnerContractVersion(Base, AuditMixin):
    """An earlier version of a contract, kept when the agency sends it again."""

    __tablename__ = "partner_contract_versions"

    id = Column(Integer, primary_key=True)
    tenant_id = Column(Integer, ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False)
    partner_id = Column(Integer, ForeignKey("partners.id", ondelete="RESTRICT"), nullable=False)
    contract_id = Column(Integer, ForeignKey("partner_contracts.id", ondelete="RESTRICT"), nullable=False)
    version = Column(SmallInteger, nullable=False)
    terms = Column(JSON, nullable=False)
    terms_hash = Column(String(64), nullable=False)
    sent_at = Column(DateTime(timezone=True), nullable=True)
    sent_by = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)

    __table_args__ = (
        Index("uq_partner_contract_versions", "contract_id", "version", unique=True),
        Index("ix_partner_contract_versions_tenant", "tenant_id", "partner_id"),
    )
