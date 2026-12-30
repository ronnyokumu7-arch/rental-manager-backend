"""The document templates Rental Garage offers, and which agency gets which.

Templates are products: each has a key with its version ("classic@1"), so a new or
better design is a new key and documents signed on an older one never change. Who
may use a template is decided here, in one place:

  - the free tenant (Royride, app/core/free_tenant.py) always gets the best one,
    including one still in preview;
  - otherwise the agency's plan decides (PLAN_CONTRACT);
  - later: a single use bought in the store (source "purchase").

Every signed contract records the template and how the agency got it ("free",
"plan", later "purchase"), which is also the record of what sells. A contract with
nothing recorded was made before templates existed: it is Classic 1, the only one
there was.
"""
from dataclasses import dataclass
from typing import Optional

from app.core.free_tenant import is_free_tenant

CLASSIC = "classic@1"
PREMIUM = "premium@1"


@dataclass(frozen=True)
class Template:
    key: str
    name: str
    file: str
    # Ready for use. A template that is not ready is never given to anyone, so it
    # can be built and reviewed on the live system without reaching a client.
    ready: bool
    # Not ready, but the free tenant (Royride) already gets it: the preview before
    # the paying plans do.
    preview: bool = False


CONTRACT_TEMPLATES = {
    # Today's contract, unchanged since before templates existed.
    CLASSIC: Template(CLASSIC, "Classic", "contract_premium.html", ready=True),
    # The formal contract (app/services/contract_formal.py). Royride previews it first;
    # Pro and Enterprise get it once the user sets ready=True.
    PREMIUM: Template(PREMIUM, "Premium", "contract_formal.html", ready=False, preview=True),
}

# Best first: the free tenant gets the first one that is ready.
CONTRACT_BEST_FIRST = (PREMIUM, CLASSIC)

# What each plan gets (agreed with the user 2026-12-30). A plan not listed here
# (free_trial, or a new one) gets Classic until someone decides otherwise.
PLAN_CONTRACT = {
    "pay_as_you_go": CLASSIC,
    "starter": CLASSIC,
    "pro": PREMIUM,
    "enterprise": PREMIUM,
}

FREE = "free"
PLAN = "plan"


@dataclass(frozen=True)
class Choice:
    key: str
    source: str  # FREE or PLAN (later also "purchase")


def _ready(key: Optional[str], *, free: bool = False) -> bool:
    template = CONTRACT_TEMPLATES.get(key or "")
    return bool(template and (template.ready or (free and template.preview)))


def contract_choice(tenant_id: Optional[int], plan: Optional[str]) -> Choice:
    """The contract template this agency gets for a contract signed now."""
    if is_free_tenant(tenant_id):
        best = next(key for key in CONTRACT_BEST_FIRST if _ready(key, free=True))
        return Choice(best, FREE)
    key = PLAN_CONTRACT.get((plan or "").strip().lower(), CLASSIC)
    return Choice(key if _ready(key) else CLASSIC, PLAN)


def contract_file(key: Optional[str]) -> str:
    """The file a recorded template draws with. Nothing recorded = Classic 1. A key
    that is no longer known also falls back to Classic rather than failing."""
    template = CONTRACT_TEMPLATES.get(key or "") or CONTRACT_TEMPLATES[CLASSIC]
    return template.file


async def _plan_of(db, tenant_id: Optional[int]) -> Optional[str]:
    from app.models.tenants import Tenant

    tenant = await db.get(Tenant, tenant_id) if tenant_id else None
    return tenant.plan if tenant else None


def _is_signed(contract) -> bool:
    from app.models.contracts import ContractStatus

    return bool(contract.signed_by_client) or contract.status == ContractStatus.signed


async def contract_template(db, contract) -> str:
    """The template a contract draws with: the one it was signed on (nothing recorded:
    Classic 1, the only one before templates), else what the agency gets today."""
    if contract.template:
        return contract.template
    if _is_signed(contract):
        return CLASSIC
    return contract_choice(contract.tenant_id, await _plan_of(db, contract.tenant_id)).key


async def freeze(db, contract) -> None:
    """At signing: record the template and how the agency got it. It never changes
    after this, whatever plan the agency moves to."""
    choice = contract_choice(contract.tenant_id, await _plan_of(db, contract.tenant_id))
    contract.template = choice.key
    contract.template_source = choice.source
