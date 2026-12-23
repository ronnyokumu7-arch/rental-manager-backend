"""The figures a contract's clauses depend on: the booking's deposit and the
car's insurance and excess (user decisions 2026-12-24).

  - Each car has its own cover: insurer, cover type, and an excess that is a fixed
    amount or a percentage of the claim with a minimum.
  - The "Insurance Excess" clause only appears when the car has an excess.
  - The "Security Deposit" clause only appears when the booking has a deposit.
  - Clause wording (editable in Business Policies) may use {insurer}, {cover},
    {excess} and {deposit}; they're filled in here.
  - An unsigned contract shows the live figures. Signing freezes them on the
    contract (signed_terms), so editing the car later never changes what was signed.
"""
from __future__ import annotations

import copy
from decimal import Decimal
from typing import Any, Optional

COVERS = {
    "comprehensive": "comprehensive cover",
    "third_party_fire_theft": "third party, fire and theft cover",
    "third_party_only": "third party only cover",
}
# Short labels for screens (the contract uses COVERS).
COVER_LABELS = {
    "comprehensive": "Comprehensive",
    "third_party_fire_theft": "Third party, fire & theft",
    "third_party_only": "Third party only",
}

EXCESS_CLAUSE = "insurance_excess"
DEPOSIT_CLAUSE = "deposit"
PLACEHOLDERS = ("{insurer}", "{cover}", "{excess}", "{deposit}")


def _num(v: Any) -> Optional[str]:
    return None if v is None else str(Decimal(str(v)))


def live_terms(booking: Any, vehicle: Any) -> dict:
    """The figures as they are now (stored as plain strings, JSON-safe)."""
    return {
        "currency": (getattr(booking, "currency_code", None) or "KES"),
        "deposit": _num(getattr(booking, "deposit_amount", None) or 0),
        "insurer": (getattr(vehicle, "insurance_company", None) or None) if vehicle else None,
        "cover": (getattr(vehicle, "insurance_cover", None) or None) if vehicle else None,
        "excess_amount": _num(getattr(vehicle, "excess_amount", None)) if vehicle else None,
        "excess_percent": _num(getattr(vehicle, "excess_percent", None)) if vehicle else None,
    }


def terms_for(contract: Any, booking: Any, vehicle: Any) -> dict:
    """What this contract shows: frozen when signed, live otherwise. A contract
    signed before this existed has no frozen figures: it keeps the live deposit
    but never gains an excess clause it wasn't signed with."""
    frozen = getattr(contract, "signed_terms", None) if contract else None
    if frozen:
        return dict(frozen)
    terms = live_terms(booking, vehicle)
    signed = bool(contract) and bool(getattr(contract, "signed_by_client", False))
    if signed:
        terms.update(excess_amount=None, excess_percent=None)
    return terms


def freeze(contract: Any, booking: Any, vehicle: Any) -> None:
    """Call when the client signs."""
    contract.signed_terms = live_terms(booking, vehicle)


def _money(currency: str, value: Decimal) -> str:
    text = f"{value:,.2f}"
    if text.endswith(".00"):
        text = text[:-3]
    return f"{currency} {text}"


def _percent(value: Decimal) -> str:
    return f"{format(value.normalize(), 'f')}%"          # 2.50 → 2.5%, 10.00 → 10%


def excess_text(terms: dict) -> Optional[str]:
    """'KES 50,000', '2.5% of the claim (at least KES 15,000)', '10% of the claim', or None."""
    cur = terms.get("currency") or "KES"
    amount = Decimal(terms["excess_amount"]) if terms.get("excess_amount") is not None else None
    percent = Decimal(terms["excess_percent"]) if terms.get("excess_percent") is not None else None
    if percent is not None and percent > 0:
        base = f"{_percent(percent)} of the claim"
        return f"{base} (at least {_money(cur, amount)})" if amount and amount > 0 else base
    if amount is not None and amount > 0:
        return _money(cur, amount)
    return None


def _values(terms: dict) -> dict:
    cur = terms.get("currency") or "KES"
    deposit = Decimal(terms.get("deposit") or 0)
    return {
        "{insurer}": terms.get("insurer") or "its insurer",
        "{cover}": COVERS.get(terms.get("cover") or "", "its insurance policy"),
        "{excess}": excess_text(terms) or "the excess on its policy",
        "{deposit}": _money(cur, deposit) if deposit > 0 else "the agreed amount",
    }


def fill(text: Optional[str], values: dict) -> Optional[str]:
    """Plain replacement: braces typed for any other reason are left alone."""
    if not text:
        return text
    for key, value in values.items():
        text = text.replace(key, value)
    return text


def apply_terms(policy_doc: Optional[dict], terms: dict) -> Optional[dict]:
    """A copy of the merged policy document with the figures filled in, and the
    excess / deposit clauses left out when there's no excess / deposit."""
    if not policy_doc:
        return policy_doc
    doc = copy.deepcopy(policy_doc)
    values = _values(terms)
    no_excess = excess_text(terms) is None
    no_deposit = Decimal(terms.get("deposit") or 0) <= 0
    for category, clauses in doc.items():
        kept = []
        for clause in clauses or []:
            if not isinstance(clause, dict):
                kept.append(clause)
                continue
            key = clause.get("clause_key")
            if (key == EXCESS_CLAUSE and no_excess) or (key == DEPOSIT_CLAUSE and no_deposit):
                continue
            clause["title"] = fill(clause.get("title"), values)
            clause["content"] = fill(clause.get("content"), values)
            kept.append(clause)
        doc[category] = kept
    return doc
