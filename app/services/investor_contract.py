"""
Investor contract creation and management.

✅ LIFECYCLE:
  - generate_investor_contract → creates contract for monthly or daily leases
  - render_and_store_investor_contract_pdf → background PDF renderer
"""
import logging
from io import BytesIO
from typing import Optional

from fastapi import UploadFile
from pathlib import Path
from starlette.datastructures import Headers
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.config import get_settings
from app.models.investor_contracts import InvestorContract, InvestorContractStatus
from app.models.vehicles import Vehicle
from app.models.users import User
from app.services.storage import delete_file, get_backend, upload_file

logger = logging.getLogger(__name__)


async def get_investor_contract_by_token(db: AsyncSession, token: str) -> Optional[InvestorContract]:
    """Fetch contract by share token."""
    stmt = select(InvestorContract).where(
        InvestorContract.share_token == token
    )
    return (await db.execute(stmt)).scalars().first()


async def get_investor_contract(db: AsyncSession, contract_id: int, tenant_id: int) -> Optional[InvestorContract]:
    """Fetch contract by ID scoped to tenant."""
    stmt = select(InvestorContract).where(
        InvestorContract.id == contract_id,
        InvestorContract.tenant_id == tenant_id
    )
    return (await db.execute(stmt)).scalars().first()


async def render_and_store_investor_contract_pdf(contract_id: int) -> None:
    """Background PDF renderer - uses its own DB session."""
    from app.db.database import AsyncSessionLocal, set_system_rls_context
    from app.services.investor_contract_pdf import generate_investor_contract_pdf

    async with AsyncSessionLocal() as db:
        await set_system_rls_context(db)
        
        # Eager-load vehicle and investor
        stmt = select(InvestorContract).options(
            selectinload(InvestorContract.vehicle).selectinload(Vehicle.owner),
            selectinload(InvestorContract.tenant),
        ).where(InvestorContract.id == contract_id)
        
        result = await db.execute(stmt)
        contract = result.scalars().unique().first()

        if not contract:
            return

        if contract.pdf_path:
            marker = "/api/v1/files/"
            marker_index = contract.pdf_path.find(marker)
            if marker_index >= 0:
                relative_path = contract.pdf_path[marker_index + len(marker):].lstrip("/")
                backend = get_backend()
                if backend.signed_url(relative_path, ttl_seconds=300):
                    return
                local_path = Path(get_settings().uploads_dir).resolve() / relative_path
                if local_path.exists() and local_path.is_file():
                    return
            elif Path(contract.pdf_path).exists():
                return
            contract.pdf_path = None

        try:
            pdf_bytes = await generate_investor_contract_pdf(contract, db)
            pdf_file = UploadFile(
                filename=f"{contract.contract_number}.pdf",
                file=BytesIO(pdf_bytes),
                headers=Headers({"content-type": "application/pdf"}),
            )
            contract.pdf_path = await upload_file(pdf_file, contract.tenant_id, "contract")
            await db.commit()
            logger.info("Generated investor contract PDF for contract %s", contract.contract_number)
        except Exception:
            await db.rollback()
            logger.exception("Investor contract PDF generation failed for contract %s", contract_id)
            raise


async def regenerate_investor_contract(
    contract_id: int,
    tenant_id: int,
    db: AsyncSession
) -> InvestorContract:
    """Delete existing contract PDF and regenerate."""
    contract = await get_investor_contract(db, contract_id, tenant_id)
    
    if not contract:
        raise ValueError(f"Investor contract {contract_id} not found")

    if contract.pdf_path:
        delete_file(contract.pdf_path, tenant_id)
    
    contract.pdf_path = None
    await db.commit()
    
    # Trigger regeneration
    await render_and_store_investor_contract_pdf(contract_id)
    
    return contract
