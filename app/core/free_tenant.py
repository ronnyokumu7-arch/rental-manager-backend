"""The free tenant: the one agency that gets everything free (Royride).

Every plan, paywall, credit or branded-document choice asks is_free_tenant() first and
leaves that agency with everything, unchanged. It can never be locked out either: the
access checks always let it through, the billing jobs skip it, and nobody can suspend,
archive, cancel or delete it (keep_free_tenant_open). Which agency it is lives only in the
server's settings (FREE_TENANT_ID on Render), never in the code and never shown to
anyone. Not set (local tests, copies of the system) = no agency is free.
"""
from typing import Optional

from app.core.config import get_settings
from app.core.errors import AuthorizationError


def is_free_tenant(tenant_id: Optional[int]) -> bool:
    free = get_settings().free_tenant_id
    return free is not None and tenant_id is not None and int(tenant_id) == free


def keep_free_tenant_open(tenant_id: Optional[int]) -> None:
    """Refuse an action that would lock the free tenant out. Any other agency: no effect."""
    if is_free_tenant(tenant_id):
        raise AuthorizationError(
            title="Protected Agency",
            message="This agency is protected: it can't be suspended, archived, cancelled or deleted.",
        )
