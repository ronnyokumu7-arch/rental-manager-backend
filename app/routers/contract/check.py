"""The public check page for a contract: /check/<check_token> in the app, the QR on
signed Premium contracts. No sign-in.

GET  /contracts/public/check/{token}           every version and its status
POST /contracts/public/check/{token}/verify    is this printed seal code genuine?
POST /contracts/public/check/{token}/original  the original PDF, for a genuine code

Anyone who has the link sees the agency, agreement and booking numbers, the car,
the renter's initial and surname, and the versions. The original PDF (with the
renter's ID and contacts) needs the seal code printed on the paper. See
app/services/contract_originals.py.
"""
from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy import select

from app.core.errors import NotFoundError, ServerError
from app.core.limiter import limiter
from app.db.database import get_db, set_public_rls_context, set_rls_context
from app.models.bookings import Booking
from app.models.contracts import Contract
from app.models.tenants import Tenant
from app.schemas.standard_response import success_with_data
from app.services import contract_originals, contract_price

router = APIRouter()


class SealCode(BaseModel):
    seal_code: str = Field(..., max_length=40, description="The code printed after OFFICIAL SEAL")


def _not_found() -> NotFoundError:
    return NotFoundError(
        title="Agreement Not Found",
        message="We couldn't find this agreement. Check that the link or QR code is complete.",
    )


async def _by_check_token(db, token: str) -> Contract:
    if not token or len(token) > 64:
        raise _not_found()
    await set_public_rls_context(db, token)
    contract = (await db.execute(select(Contract).where(Contract.check_token == token))).scalars().first()
    if not contract:
        raise _not_found()
    await set_rls_context(db, tenant_id=contract.tenant_id)
    return contract


def _short_name(full: Optional[str]) -> Optional[str]:
    """'John Doe' -> 'J. Doe' (enough to recognise, not enough to misuse)."""
    parts = (full or "").split()
    if not parts:
        return None
    if len(parts) == 1:
        return parts[0][:1].upper() + "."
    return f"{parts[0][:1].upper()}. {parts[-1].title()}"


def _iso(value) -> Optional[str]:
    return value.isoformat() if value else None


async def agreement_data(db, contract: Contract) -> dict:
    """What the check page shows for an agreement (also used by /check/{token})."""
    booking = await db.get(Booking, contract.booking_id)
    tenant = await db.get(Tenant, contract.tenant_id)
    shown = await contract_price.shown(db, contract, booking) if booking else {}
    car = shown.get("vehicle") or {}
    client = shown.get("client") or {}
    period = shown.get("booking") or {}
    versions = await contract_originals.versions(db, contract)
    return {
        "agency": (getattr(tenant, "name", None) or "").upper() or None,
        "contract_number": contract.contract_number,
        "booking_number": getattr(booking, "booking_number", None),
        "vehicle": " ".join(str(x) for x in (car.get("make"), car.get("model")) if x) or None,
        "plate": car.get("plate_number"),
        # A company that hires is named in full; a person never is.
        "renter": (shown.get("company") or {}).get("name") or _short_name(client.get("full_name")),
        "pickup_at": period.get("start_date"),
        "return_at": period.get("end_date"),
        "current_version": contract.version or 1,
        "versions": [{**v, "signed_at": _iso(v["signed_at"]), "replaced_at": _iso(v["replaced_at"])} for v in versions],
    }


@router.get("/public/check/{token}", response_model=dict)
@limiter.limit("30/minute")
async def check_contract(request: Request, token: str, db=Depends(get_db)):
    contract = await _by_check_token(db, token)
    return success_with_data(
        title="Agreement Found",
        message="Here is every version of this agreement and whether it is valid.",
        data=await agreement_data(db, contract),
    )


async def agreement_verify(db, contract: Contract, seal_code: str) -> dict:
    found = await contract_originals.match(db, contract, seal_code)
    if not found:
        return success_with_data(
            title="No Match",
            message="This seal code doesn't match any signed version of this agreement. The copy may not be genuine.",
            data={"matched": False},
        )
    status = next((v["status"] for v in await contract_originals.versions(db, contract) if v["version"] == found.version),
                  contract_originals.EXPIRED)
    return success_with_data(
        title="Genuine",
        message=f"This seal code belongs to version {found.version} of this agreement.",
        data={"matched": True, "version": found.version, "status": status,
              "signed_at": _iso(found.signed_at), "seal_code": found.seal_code},
    )


@router.post("/public/check/{token}/verify", response_model=dict)
@limiter.limit("10/minute")
async def verify_seal(request: Request, token: str, payload: SealCode, db=Depends(get_db)):
    return await agreement_verify(db, await _by_check_token(db, token), payload.seal_code)


async def agreement_original(db, contract: Contract, seal_code: str) -> Response:
    found = await contract_originals.match(db, contract, seal_code)
    if not found:
        raise NotFoundError(
            title="No Match",
            message="This seal code doesn't match any signed version of this agreement.",
        )
    pdf = await contract_originals.fetch(found)
    if pdf is None:
        raise ServerError(
            title="Original Not Available",
            message="We couldn't open the original just now. Please try again in a moment.",
        )
    return Response(
        content=pdf, media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="contract-{contract.contract_number}-v{found.version}-original.pdf"'},
    )


@router.post("/public/check/{token}/original")
@limiter.limit("10/minute")
async def original_pdf(request: Request, token: str, payload: SealCode, db=Depends(get_db)):
    return await agreement_original(db, await _by_check_token(db, token), payload.seal_code)
