from app.models.drivers import Driver, DriverEmploymentType, DriverStatus, DriverVerificationStatus
from app.models.bookings import Booking
from app.models.clients import Client
from app.models.client_invite import ClientInvite, ClientInviteStatus
from app.models.commission import CommissionEvent, CommissionStatus
from app.models.commission_payment import CommissionPayment, CommissionPaymentStatus
from app.models.contracts import Contract
from app.models.invoices import Invoice
from app.models.password_reset import PasswordResetToken
from app.models.payments import Payment
from app.models.platform_settings import PlatformSettings
from app.models.refresh_tokens import RefreshToken
from app.models.subscriptions import Subscription
from app.models.tenant_policies import TenantPolicy
from app.models.tenant_profile import TenantProfile
from app.models.tenants import Tenant
from app.models.users import User
from app.models.vehicles import Vehicle
from app.models.activity_log import ActivityLog
from app.models.role_template import RoleTemplate
from app.models.task import Task
from app.models.payment_gateways import (
    AirtelMoneyConfig,
    BankAccountConfig,
    MpesaConfig,
    PaypalConfig,
    StripeConfig,
)
# ✅ NEW: Import Investor Lease models
from app.models.investor_leases import InvestorLease, LeaseType, LeaseStatus

# ✅ CRITICAL FIX: Import InvestorContract so SQLAlchemy can resolve the string "InvestorContract" in Booking/Vehicle/Tenant
from app.models.investor_contracts import InvestorContract
from app.models.investor_ledger import (
    InvestorLedgerEntry,
    InvestorLedgerStatus,
    InvestorLedgerType,
)
from app.partners.models import (
    Partner,
    PartnerAgreement,
    PartnerAgreementStatus,
    PartnerLedgerEntry,
    PartnerLedgerEntryType,
    PartnerNotification,
    PartnerRefreshToken,
    PartnerTrip,
    PartnerTripStatus,
    PartnerVehicleAssignment,
)

__all__ = [
    "Driver",
    "DriverEmploymentType",
    "DriverStatus",
    "DriverVerificationStatus",  # ✅ NEW: Added verification status enum
    "Booking",
    "Client",
    "CommissionEvent",
    "CommissionStatus",
    "CommissionPayment",
    "CommissionPaymentStatus",
    "Contract",
    "Invoice",
    "PasswordResetToken",
    "Payment",
    "PlatformSettings",
    "RefreshToken",
    "Subscription",
    "TenantPolicy",
    "TenantProfile",
    "Tenant",
    "User",
    "Task",
    "Vehicle",
    "ActivityLog",
    "RoleTemplate",
    "MpesaConfig",
    "StripeConfig",
    "PaypalConfig",
    "ClientInvite",
    "ClientInviteStatus",
    "AirtelMoneyConfig",
    "BankAccountConfig",
    # ✅ NEW: Export Investor Lease models
    "InvestorLease",
    "LeaseType",
    "LeaseStatus",
    # ✅ CRITICAL FIX: Export InvestorContract
    "InvestorContract",
    "InvestorLedgerEntry",
    "InvestorLedgerStatus",
    "InvestorLedgerType",
    "Quotation",
    "QuotationStatus",
]
from app.models.quotations import Quotation, QuotationStatus
