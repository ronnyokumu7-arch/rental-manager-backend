"""The document templates Rental Garage offers, and which agency gets which.

Templates are products: each has a key with its version ("classic@1"), so a new or
better design is a new key and documents signed on an older one never change. Who
may use a template is decided here, in one place:

  - the free tenant (Royride, app/core/free_tenant.py) always gets the best one,
    including one still in preview;
  - while the launch promotion is on (PROMOTION), every agency gets the best ready
    one free (user decision 2026-12-30: "let everyone use everything for free now,
    but keep them as pro features anyway");
  - otherwise the agency's plan decides (PLAN_CONTRACT);
  - later: a single use bought in the store (source "purchase").

Every signed contract records the template and how the agency got it ("free",
"promotion", "plan", later "purchase"), which is also the record of what sells.
Turning the promotion off never changes a signed contract. A contract with
nothing recorded was made before templates existed: it is Classic 1, the only one
there was.
"""
from dataclasses import dataclass
from typing import Optional

from app.core.free_tenant import is_free_tenant

CLASSIC = "classic@1"
PREMIUM = "premium@1"
PREMIUM_2 = "premium@2"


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
    # The formal contract (app/services/contract_formal.py). Approved for every agency
    # 2026-12-30 after Royride's preview; a Pro and Enterprise feature (PLAN_CONTRACT).
    PREMIUM: Template(PREMIUM, "Premium", "contract_formal.html", ready=True),
    # Premium 2: the same words and data, a calmer first page (two wide party columns,
    # the vehicle as its own ruled schedule) and the seal stamped over the lines. In
    # preview: Royride gets it first; every other agency keeps Premium 1 until it is
    # approved (then: ready=True, and PLAN_CONTRACT's Premium plans move to it).
    PREMIUM_2: Template(PREMIUM_2, "Premium", "contract_formal_2.html", ready=False, preview=True),
}

# The formal look (contract_formal.py: its context, footer and margins), every version.
FORMAL = (PREMIUM, PREMIUM_2)

# Best first: the free tenant gets the first one that is ready.
CONTRACT_BEST_FIRST = (PREMIUM_2, PREMIUM, CLASSIC)

# What each plan gets (agreed with the user 2026-12-30). A plan not listed here
# (free_trial, or a new one) gets Classic until someone decides otherwise.
PLAN_CONTRACT = {
    "pay_as_you_go": CLASSIC,
    "starter": CLASSIC,
    "pro": PREMIUM,
    "enterprise": PREMIUM,
}

# The launch promotion: every agency gets every template free, whatever its plan.
# The plans above stay as they are, so turning this off puts them back in charge.
PROMOTION = True

FREE = "free"
PROMO = "promotion"
PLAN = "plan"


@dataclass(frozen=True)
class Choice:
    key: str
    source: str  # FREE, PROMO or PLAN (later also "purchase")


def _ready(key: Optional[str], *, free: bool = False) -> bool:
    template = CONTRACT_TEMPLATES.get(key or "")
    return bool(template and (template.ready or (free and template.preview)))


def contract_choice(tenant_id: Optional[int], plan: Optional[str]) -> Choice:
    """The contract template this agency gets for a contract signed now."""
    if is_free_tenant(tenant_id):
        best = next(key for key in CONTRACT_BEST_FIRST if _ready(key, free=True))
        return Choice(best, FREE)
    if PROMOTION:
        best = next(key for key in CONTRACT_BEST_FIRST if _ready(key))
        return Choice(best, PROMO)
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
