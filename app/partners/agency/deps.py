"""Who may manage partners: the agency's own admins, inside their own agency."""
from fastapi import Depends

from app.core.errors import AuthorizationError
from app.dependencies.auth import get_current_user
from app.models.users import User, UserRole


async def require_partner_admin(current_user: User = Depends(get_current_user)) -> User:
    """Agency admins only. Super admins can't act inside an agency's partner
    relationships, and staff can't see partner money."""
    if current_user.role != UserRole.tenant_admin or current_user.tenant_id is None:
        raise AuthorizationError(
            title="Admins Only",
            message="Only your agency's admins can manage partners.",
        )
    return current_user
