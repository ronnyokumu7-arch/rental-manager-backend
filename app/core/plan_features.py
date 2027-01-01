"""Paid-plan features that are not document templates: who gets them.

Same three rules as the contract templates (app/services/document_templates.py):
  1. the free tenant (Royride) always gets everything;
  2. while the launch promotion is on (document_templates.PROMOTION, one switch
     for the whole app), every agency gets everything;
  3. otherwise the agency's plan decides (FEATURE_PLANS).

The app has the same list in src/lib/plans/features.ts, but that only decides
what the app shows; this is the check that counts.
"""
from __future__ import annotations

from typing import Literal, Optional

from app.core.free_tenant import is_free_tenant

PlanFeature = Literal["car_gallery", "car_share_link", "car_catalogue"]

_PAID = ("pro", "enterprise")

FEATURE_PLANS: dict[str, tuple[str, ...]] = {
    "car_gallery": _PAID,
    "car_share_link": _PAID,
    "car_catalogue": _PAID,
}


def has_feature(feature: PlanFeature, tenant_id: Optional[int], plan: Optional[str]) -> bool:
    from app.services.document_templates import PROMOTION

    if is_free_tenant(tenant_id) or PROMOTION:
        return True
    return (plan or "").strip().lower() in FEATURE_PLANS[feature]
