# app/routers/link_previews.py
"""
Labels for shared-link previews (the card WhatsApp, email and chat apps show
when an agency sends a client an invoice, contract or quotation link).

GET /link-preview/{kind}/{token} (public), kind = invoice | contract | quotation
    Returns only the agency's name and the document number, e.g.
    "Invoice INV-0042 from Royride Car Hire". Nothing about the client, the car
    or any amount: a preview can be seen by anyone the link is forwarded to.

    Read-only. The full public views can create or refresh things when opened
    (the contract view makes sure its invoice has a payment link); this never
    does, so a chat app's preview robot changes nothing.

    Same token rules as the pages, through the same loaders (public-token RLS,
    then the owning agency's scope): unknown → 404, expired → 410, voided
    invoice → 400. The app then shows plain wording instead.
"""
from typing import Literal

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.limiter import limiter
from app.db.database import get_db
from app.models.invoices import InvoiceStatus
from app.models.tenants import Tenant
from app.routers.contract.public import _load_contract_by_token
from app.routers.invoice.public import _load_invoice_by_token, _voided_doc_error
from app.routers.quotations import _public_quotation

router = APIRouter(prefix="/link-preview", tags=["Link previews"])

LinkKind = Literal["invoice", "contract", "quotation"]


class LinkPreviewOut(BaseModel):
    # "invoice" links can also carry a quotation (doc_type), so the app is told which.
    kind: Literal["invoice", "contract", "quotation"]
    agency_name: str
    number: str


@router.get("/{kind}/{token}", response_model=LinkPreviewOut)
@limiter.limit("60/minute")
async def link_preview(
    request: Request, kind: LinkKind, token: str, db: AsyncSession = Depends(get_db)
) -> LinkPreviewOut:
    if kind == "invoice":
        invoice = await _load_invoice_by_token(db, token)
        if invoice.status == InvoiceStatus.void:
            raise _voided_doc_error()
        tenant_id, number = invoice.tenant_id, invoice.invoice_number
        shown_kind = "quotation" if invoice.doc_type == "quotation" else "invoice"
    elif kind == "contract":
        contract = await _load_contract_by_token(db, token)
        tenant_id, number, shown_kind = contract.tenant_id, contract.contract_number, "contract"
    else:
        quotation = await _public_quotation(db, token)
        tenant_id, number, shown_kind = quotation.tenant_id, quotation.quotation_number, "quotation"

    tenant = await db.get(Tenant, tenant_id)
    return LinkPreviewOut(kind=shown_kind, agency_name=tenant.name if tenant else "", number=number)
