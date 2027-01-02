"""The PDF of a company's terms, in the contracts' look (app/templates/company_terms.html)."""
import asyncio
import logging
from html import escape

from sqlalchemy.ext.asyncio import AsyncSession

from app.companies import terms as rules
from app.companies.models import Company, CompanyTerms
from app.core.errors import ServerError
from app.services import document_art, invoice_pdf
from app.services.browser_pool import browser_pool
from app.services.contract_pdf import resolve_signature_data_uri, template_env

logger = logging.getLogger(__name__)


def file_name(company: Company, terms: CompanyTerms) -> str:
    plain = "".join(c if c.isascii() and c.isalnum() else "-" for c in company.name.lower())
    return f"company-terms-{'-'.join(p for p in plain.split('-') if p)}-v{terms.version}.pdf"


async def render_html(db: AsyncSession, terms: CompanyTerms, company: Company) -> tuple[str, str]:
    """(page, footer)."""
    doc = await rules.document(db, terms, company)
    agency, hirer = doc["parties"]["agency"], doc["parties"]["company"]
    signed = terms.status == "signed"
    brand = invoice_pdf._document_brand(agency["name"], terms.tenant_id)
    theme = invoice_pdf.THEMES[brand]
    code = rules.fingerprint([doc["hash"], doc["parties"], terms.signer_name, str(terms.signed_at), terms.signature_url])[:16].upper() if signed else None
    html = template_env.get_template("company_terms.html").render(
        fonts=invoice_pdf._FONTS, theme=theme, brand=brand, style=invoice_pdf.OWN_BRAND,
        platform_wordmark=invoice_pdf._RG_WORDMARK,
        art_top=document_art.band(f"{terms.tenant_id}:company-terms:{company.id}:v{terms.version}", brand=brand),
        agency=agency, company=hirer, clauses=doc["clauses"], version=terms.version, signed=signed, code=code,
        signer_name=terms.signer_name, signer_title=terms.signer_title,
        signed_on=invoice_pdf.day(terms.signed_at) if signed else None,
        signed_at=invoice_pdf.day_time(terms.signed_at) if signed else None,
        made_on=invoice_pdf.day(terms.created_at),
        signature=await resolve_signature_data_uri(terms.signature_url) if signed else None,
        agency_signature=await resolve_signature_data_uri(agency["signature"]) if agency.get("signature") else None,
    )
    footer = (
        '<div style="width:100%;padding:0 16mm;font-family:Arial,\'Liberation Sans\',sans-serif;font-size:6.6pt;color:#8A847D;'
        f'-webkit-print-color-adjust:exact;"><div style="border-top:0.25mm solid {theme["rule"]};padding-top:2.2mm;display:flex;'
        f'justify-content:space-between;"><span>{escape(agency["name"])} · Company terms · {escape(hirer["name"])} · '
        f'Version {terms.version}</span><span>{"FINGERPRINT " + code if code else "DRAFT · NOT SIGNED"}</span>'
        '<span>Page <span class="pageNumber"></span> of <span class="totalPages"></span></span></div></div>')
    return html, footer


async def render(db: AsyncSession, terms: CompanyTerms, company: Company) -> bytes:
    html, footer = await render_html(db, terms, company)
    async with browser_pool.rendering():
        for attempt in (1, 2):
            page = None
            try:
                browser = await browser_pool.get_browser(force_restart=attempt == 2)
                page = await browser.newPage()
                await page.setContent(html)
                await asyncio.sleep(0.3)
                await page.evaluate("() => document.fonts.ready.then(() => true)")
                return await page.pdf(
                    format="A4", printBackground=True, preferCSSPageSize=True, displayHeaderFooter=True,
                    headerTemplate="<span></span>", footerTemplate=footer,
                    margin={"top": "14mm", "right": "0mm", "bottom": "20mm", "left": "0mm"})
            except Exception:
                logger.exception("Company terms PDF failed (attempt %s)", attempt)
            finally:
                if page is not None:
                    try:
                        await page.close()
                    except Exception:
                        pass
    raise ServerError(title="PDF Not Ready", message="We couldn't make the PDF just now. Please try again in a moment.")
