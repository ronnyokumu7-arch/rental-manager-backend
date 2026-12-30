# app/api/routes/tenant_profile.py (or app/routers/tenant_profile.py)
"""
Tenant Profile CRUD — self-service for Tenant Admins, management for Super Admins.

✅ ERROR SYSTEM: typed AppException subclasses (app.core.errors).
"""
from typing import Optional

from fastapi import APIRouter, Depends, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import BadRequestError, ConflictError, NotFoundError
from app.db.database import get_db  # ✅ Updated to async DB path
from app.core.limiter import limiter   # 🚨 Rate limiter
from app.dependencies.auth import get_current_user
from app.dependencies.rbac import require_role
from app.models.tenant_profile import TenantProfile
from app.models.users import User, UserRole
from app.models.tenants import Tenant
from app.schemas.tenant_profile import TenantProfileCreate, TenantProfileOut, TenantProfileUpdate
from app.services.cache import invalidate_tenant_cache
from app.services.activity_log import ActivityLogService
from app.services import contract_clauses

router = APIRouter(prefix="/tenant-profile", tags=["tenant-profile"])

# Allow both Tenant Admins (self-service) and Super Admins (management)
tenant_admin_or_super = Depends(require_role([UserRole.tenant_admin, UserRole.super_admin]))


def _get_target_tenant_id(user: User, tenant_id: Optional[int] = None) -> int:
    """Resolves target tenant_id based on user role and parameter input."""
    if user.role == UserRole.super_admin:
        if tenant_id:
            return tenant_id
        if user.tenant_id:
            return user.tenant_id
        raise BadRequestError(
            title="Missing Tenant ID",
            message="Super Admins must specify a tenant_id parameter.",
        )
    return user.tenant_id


def _clean_string(value: str | None) -> str | None:
    """Helper to sanitize inputs before DB insertion."""
    if isinstance(value, str):
        cleaned = value.strip()
        return cleaned if cleaned else None
    return None


@router.get("/", response_model=TenantProfileOut)
@limiter.limit("60/minute")
async def get_profile(
    request: Request,
    tenant_id: Optional[int] = None,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    target_id = _get_target_tenant_id(current_user, tenant_id)
    
    stmt = select(TenantProfile).where(TenantProfile.tenant_id == target_id)
    profile = (await db.execute(stmt)).scalars().first()
    
    if not profile:
        raise NotFoundError(
            title="Profile Not Found",
            message="Tenant profile has not been set up yet.",
        )
    return profile


@router.post("/", response_model=TenantProfileOut, status_code=201)
@limiter.limit("10/minute")  # 🚨 STRICT: Profile creation is a rare, heavy operation
async def create_profile(
    request: Request,
    payload: TenantProfileCreate,
    tenant_id: Optional[int] = None,
    db: AsyncSession = Depends(get_db),
    current_user: User = tenant_admin_or_super,
):
    target_id = _get_target_tenant_id(current_user, tenant_id)
    
    # Prevent duplicate profiles
    stmt = select(TenantProfile).where(TenantProfile.tenant_id == target_id)
    existing = (await db.execute(stmt)).scalars().first()
    
    if existing:
        raise ConflictError(
            title="Profile Exists",
            message="Profile already exists for this tenant. Use PATCH to update.",
        )
        
    # Signed contracts keep the (empty) master terms and notes they were signed with.
    await contract_clauses.protect_notes(db, target_id)

    # Generate consistent contract prefix
    contract_prefix = f"T{target_id:04d}"
    
    # Map Pydantic fields to DB columns explicitly to avoid alias issues
    profile = TenantProfile(
        tenant_id=target_id,
        company_name=_clean_string(payload.company_name),
        address=_clean_string(payload.business_location), # Maps wizard.business_location -> DB.address
        phone=_clean_string(payload.phone),
        email=_clean_string(payload.email),
        website=_clean_string(payload.website),
        tax_number=payload.kra_pin.upper() if payload.kra_pin else None, # Maps wizard.kra_pin -> DB.tax_number
        logo_url=_clean_string(payload.logo_url),
        contract_prefix=contract_prefix,
        contract_terms=_clean_string(payload.contract_terms), # ✅ FIXED: was incorrectly mapped to contract_footer
        contract_footer=_clean_string(payload.contract_footer), # ✅ FIXED: was missing
        company_signature_path=_clean_string(payload.company_signature_path), # ✅ NEW: Agency default signature
    )
    
    db.add(profile)

    # ✅ FIXED: Keep Tenant.name in sync when a profile is created with a company name
    if profile.company_name:
        tenant_stmt = select(Tenant).where(Tenant.id == target_id)
        tenant = (await db.execute(tenant_stmt)).scalars().first()
        if tenant:
            tenant.name = profile.company_name

    await db.commit()
    await db.refresh(profile)

    # ✅ Invalidate tenant cache (profile data is joined in the tenant list view)
    await invalidate_tenant_cache()
    
    # ✅ Log the profile creation
    await ActivityLogService.log(
        db=db, tenant_id=target_id, user_id=current_user.id,
        action="create_tenant_profile", target_type="tenant_profile", target_id=profile.id,
        details={"company_name": profile.company_name}
    )
    await db.commit()  # Commit the activity log flush

    return profile


@router.patch("/", response_model=TenantProfileOut)
@limiter.limit("20/minute")
async def update_profile(
    request: Request,
    payload: TenantProfileUpdate,
    tenant_id: Optional[int] = None,
    db: AsyncSession = Depends(get_db),
    current_user: User = tenant_admin_or_super,
):
    target_id = _get_target_tenant_id(current_user, tenant_id)
    
    stmt = select(TenantProfile).where(TenantProfile.tenant_id == target_id)
    profile = (await db.execute(stmt)).scalars().first()
    
    if not profile:
        raise NotFoundError(
            title="Profile Not Found",
            message="Profile not found. Please create one first.",
        )
        
    # Update only provided fields
    update_data = payload.model_dump(exclude_unset=True)

    # Changing the master terms or additional notes: signed contracts first save
    # the ones they were signed with (contract_clauses.protect_notes).
    if any(
        field in update_data and _clean_string(update_data[field]) != getattr(profile, field)
        for field in ("contract_terms", "contract_footer")
    ):
        await contract_clauses.protect_notes(db, target_id)
    
    for field, value in update_data.items():
        # Handle specific mappings for wizard-friendly names
        if field == "business_location":
            setattr(profile, "address", _clean_string(value))
        elif field == "kra_pin":
            setattr(profile, "tax_number", value.upper() if value else None)
        elif field == "contract_terms":
            setattr(profile, "contract_terms", _clean_string(value)) # ✅ FIXED: was mapping to contract_footer
        elif field == "contract_footer":
            setattr(profile, "contract_footer", _clean_string(value)) # ✅ FIXED: added missing mapping
        else:
            # Direct mapping for standard fields (including company_signature_path)
            if isinstance(value, str):
                setattr(profile, field, _clean_string(value))
            else:
                setattr(profile, field, value)

    # ✅ FIXED: Sync Tenant.name with profile.company_name in the SAME commit.
    # Invoice/contract PDFs + public views read tenant.name — without this
    # they stay stale after a Settings rename.
    if "company_name" in update_data and profile.company_name:
        tenant_stmt = select(Tenant).where(Tenant.id == target_id)
        tenant = (await db.execute(tenant_stmt)).scalars().first()
        if tenant:
            tenant.name = profile.company_name
            
    await db.commit()
    await db.refresh(profile)

    # ✅ Invalidate tenant cache
    await invalidate_tenant_cache()
    
    # ✅ Log the profile update
    await ActivityLogService.log(
        db=db, tenant_id=target_id, user_id=current_user.id,
        action="update_tenant_profile", target_type="tenant_profile", target_id=profile.id,
        details={"changed_fields": list(update_data.keys())}
    )
    await db.commit()  # Commit the activity log flush

    return profile
