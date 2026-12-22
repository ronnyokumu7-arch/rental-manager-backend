"""The PDF of a digital partner contract, add-on or notice: its frozen wording plus the signatures."""
import asyncio
import logging
from datetime import date, datetime

from app.core.errors import BadRequestError, ServerError
from app.partners.contracts import reference
from app.partners.earnings import PLATFORM_TZ
from app.partners.models import PartnerContract
from app.services.browser_pool import browser_pool
from app.services.contract_pdf import resolve_signature_data_uri, template_env

logger = logging.getLogger(__name__)

STATUS_LABEL = {
    "sent": "Waiting for the partner to sign",
    "changes_requested": "Partner asked for changes",
    "partner_signed": "Waiting for the agency to countersign",
    "cancelled": "Cancelled",
}


def _when(moment: datetime | None) -> str | None:
    return moment.astimezone(PLATFORM_TZ).strftime("%d %b %Y, %H:%M") if moment else None


async def contract_pdf(contract: PartnerContract) -> bytes:
    if contract.method != "digital" or not contract.terms:
        raise BadRequestError(title="No PDF for paper contracts", message="Open the signed copy instead.")
    html = template_env.get_template("partner_contract.html").render(
        reference=reference(contract),
        kind=contract.kind or "contract",
        day=lambda iso: date.fromisoformat(iso).strftime("%d %b %Y") if iso else "",
        per=lambda rate_type: "a month" if rate_type == "monthly" else "a day",
        terms=contract.terms,
        starts_on=date.fromisoformat(contract.terms["starts_on"]).strftime("%d %b %Y"),
        signed=contract.status == "signed",
        status_label=STATUS_LABEL.get(contract.status, contract.status),
        fingerprint=(contract.terms_hash or "")[:16].upper(),
        partner_signer=contract.partner_signer_name,
        partner_signed_at=_when(contract.partner_signed_at),
        partner_signature=await resolve_signature_data_uri(contract.partner_signature_url) if contract.partner_signature_url else None,
        agency_signer=contract.agency_signer_name,
        agency_signed_at=_when(contract.agency_signed_at),
        agency_signature=await resolve_signature_data_uri(contract.agency_signature_url) if contract.agency_signature_url else None,
    )
    for attempt in (1, 2):
        page = None
        try:
            browser = await browser_pool.get_browser(force_restart=attempt == 2)
            page = await browser.newPage()
            await page.setContent(html)
            await asyncio.sleep(0.2)
            return await page.pdf(format="A4", printBackground=True, preferCSSPageSize=True)
        except Exception:
            logger.exception("Partner contract PDF failed (attempt %s)", attempt)
        finally:
            if page is not None:
                try:
                    await page.close()
                except Exception:
                    pass
    raise ServerError(title="PDF not ready", message="We couldn't make the PDF just now. Please try again in a moment.")
