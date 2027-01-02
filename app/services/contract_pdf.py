import os
import base64
import asyncio
import urllib.request
from typing import Optional, Any
from pathlib import Path
from jinja2 import Environment, FileSystemLoader, select_autoescape
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.config import get_settings
from app.models.contracts import Contract
from app.companies.payer import is_company_trip, payer
from app.models.bookings import Booking
from app.models.clients import Client
from app.models.vehicles import Vehicle
from app.models.drivers import Driver
from app.models.tenants import Tenant
from app.models.tenant_profile import TenantProfile
from app.services.browser_pool import browser_pool
from app.services.storage import get_backend
from app.services import business_policy, contract_clauses, contract_formal, contract_originals, contract_price, contract_terms, document_templates
from app.services.markdown_lite import markdown_to_html

BASE_DIR = Path(__file__).resolve().parent.parent
template_env = Environment(
    loader=FileSystemLoader(BASE_DIR / "templates"),
    autoescape=select_autoescape(['html', 'xml'])
)

template_env.filters['markdown_to_html'] = markdown_to_html


async def resolve_signature_data_uri(obj: Any, attr_name: str = "signature_image_path") -> Optional[str]:
    """
    ✅ OPTIMIZED SIGNATURE RESOLVER
    Reduced timeout from 15s to 3s to prevent hanging on slow storage responses.
    """
    ref = getattr(obj, attr_name, None) if not isinstance(obj, str) else obj
    if not ref:
        return None

    loop = asyncio.get_running_loop()

    def _fetch(url: str) -> Optional[bytes]:
        try:
            # ✅ OPTIMIZATION: 3-second timeout prevents event loop blocking
            with urllib.request.urlopen(url, timeout=3) as resp:
                return resp.read()
        except Exception as e:
            print(f"❌ Failed to fetch signature bytes ({attr_name}): {e}")
            return None

    def _to_data_uri(data: bytes) -> str:
        return "data:image/png;base64," + base64.b64encode(data).decode("utf-8")

    # 1. ✅ Authenticated API URL produced by upload_file()
    api_base = get_settings().public_url_base.rstrip("/")
    files_prefix = f"{api_base}/api/v1/files/"
    if ref.startswith(files_prefix):
        relative_path = ref[len(files_prefix):].lstrip("/")

        # a) Cloudinary backend → short-lived signed URL → fetch bytes
        backend = get_backend()
        signed = backend.signed_url(relative_path, ttl_seconds=300)
        if signed:
            data = await loop.run_in_executor(None, _fetch, signed)
            if data:
                return _to_data_uri(data)

        # b) Local backend (or signed_url failure) → read from disk
        upload_dir = Path(get_settings().uploads_dir).resolve()
        local_path = (upload_dir / relative_path).resolve()
        try:
            local_path.relative_to(upload_dir)  # safety: no path traversal
            if local_path.exists() and local_path.is_file():
                with open(local_path, "rb") as f:
                    return _to_data_uri(f.read())
        except ValueError:
            pass

        print(f"⚠️ Could not resolve signature via storage backend ({attr_name}): {ref}")
        return None

    # 2. Direct Cloudinary / public http(s) URL
    if ref.startswith("http://") or ref.startswith("https://"):
        data = await loop.run_in_executor(None, _fetch, ref)
        if data:
            return _to_data_uri(data)
        return None

    # 3. Data URI stored directly in the column
    if ref.startswith("data:"):
        return ref

    # 4. Legacy local file path (ephemeral — does not survive Render deploys)
    if os.path.exists(ref):
        try:
            with open(ref, "rb") as img_file:
                return _to_data_uri(img_file.read())
        except Exception as e:
            print(f"❌ Error encoding local signature ({attr_name}): {e}")
            return None

    print(f"⚠️ Signature reference unusable ({attr_name}): {ref}")
    return None


async def generate_contract_pdf(contract: Contract, db: AsyncSession) -> bytes:
    # 1. ✅ OPTIMIZED SINGLE QUERY with eager loading (Replaces 6 separate queries)
    stmt = (
        select(Contract)
        .options(
            selectinload(Contract.booking).selectinload(Booking.vehicle),
            selectinload(Contract.booking).selectinload(Booking.tenant).selectinload(Tenant.profile),
        )
        .where(Contract.id == contract.id)
    )
    result = await db.execute(stmt)
    loaded_contract = result.scalars().unique().first()
    
    if not loaded_contract or not loaded_contract.booking:
        raise ValueError("Contract or associated booking not found")
        
    booking = loaded_contract.booking
    vehicle = booking.vehicle
    tenant = booking.tenant
    tenant_profile = tenant.profile if tenant else None

    # 2. ✅ SIGNATURES: resolve via storage service
    signature_data_uri = None
    if loaded_contract.signed_by_client:
        signature_data_uri = await resolve_signature_data_uri(loaded_contract, "signature_image_path")

    handover_signature_data_uri = None
    if loaded_contract.handover_signed_at:
        handover_signature_data_uri = await resolve_signature_data_uri(loaded_contract, "handover_signature_image_path")

    company_signature_data_uri = None
    if tenant_profile and getattr(tenant_profile, "company_signature_path", None):
        company_signature_data_uri = await resolve_signature_data_uri(tenant_profile, "company_signature_path")

    # ✅ POLICY DOCUMENT: 3-category merged doc (defaults + overrides + custom clauses)
    # The clause wording as signed (contract_clauses), else the agency's wording now.
    policy_doc = await contract_clauses.for_contract(db, loaded_contract)
    # Only the clauses for this booking's service (a clause's "applies to").
    policy_doc = business_policy.for_service(policy_doc, getattr(booking, "service_type", None))
    # The deposit and the car's insurance/excess filled in (frozen once signed).
    terms = contract_terms.terms_for(loaded_contract, booking, vehicle)
    # A company pays: the driver signs without prices, and the deposit is the company's.
    paid_by = payer(booking, None).name if is_company_trip(booking) else None
    policy_doc = contract_terms.apply_terms(policy_doc, {**terms, "deposit": None} if paid_by else terms)

    # The price, dates, client, car and driver: as signed, else as they are now.
    shown = contract_price.view(await contract_price.shown(db, loaded_contract, booking))

    # 3. PREPARE CONTEXT FOR JINJA2 TEMPLATE
    context = {
        "contract": loaded_contract,
        **shown,        # booking, client, vehicle, driver, price
        "paid_by": paid_by,
        "tenant": tenant,
        "tenant_profile": tenant_profile,
        "signature_data_uri": signature_data_uri,
        "handover_signature_data_uri": handover_signature_data_uri,
        "company_signature_data_uri": company_signature_data_uri,
        "policy_doc": policy_doc,
        # The master terms and additional notes: as signed, else today's.
        "contract_notes": contract_clauses.notes_for(loaded_contract, tenant_profile),
    }

    # 4. RENDER HTML
    # The template it was signed on, else the one the agency gets (document_templates).
    key = await document_templates.contract_template(db, loaded_contract)
    # Classic prints exactly as it always has. Premium adds its look and a footer on
    # every page (number, version, seal, Page x of y): app/services/contract_formal.py.
    pdf_options = {
        "format": "A4", "printBackground": True, "preferCSSPageSize": True,
        "margin": {"top": "0mm", "right": "0mm", "bottom": "0mm", "left": "0mm"},
    }
    formal = key in document_templates.FORMAL
    if formal:
        saved = await contract_originals.stored_code(db, loaded_contract.id, loaded_contract.version or 1)
        service = getattr(booking, "service_type", None) or "selfdrive"
        transfer = None
        if service == "airport_transfer":
            from app.models.airport_transfer import AirportTransfer

            row = (await db.execute(select(AirportTransfer).where(AirportTransfer.booking_id == booking.id))).scalars().first()
            transfer = contract_formal.transfer_view(row, shown.get("booking"))
        context.update(contract_formal.context(loaded_contract, tenant, tenant_profile, shown, terms, saved,
                                               service, transfer, show_version=key == document_templates.PREMIUM))
        pdf_options.update(
            displayHeaderFooter=True,
            headerTemplate="<span></span>",
            footerTemplate=contract_formal.footer(context, loaded_contract.contract_number,
                                                  show_version=key == document_templates.PREMIUM),
            margin={"top": contract_formal.MARGIN_TOP, "right": "0mm",
                    "bottom": contract_formal.MARGIN_BOTTOM, "left": "0mm"},
        )
    template = template_env.get_template(document_templates.contract_file(key))
    html_content = template.render(**context)

    # 5. ✅ OPTIMIZED PDF GENERATION WITH BROWSER POOL & AUTO-RETRY
    #    ✅ setContent() in pyppeteer takes ONLY the html string (no options dict).
    #    The 0.3s settle is kept (proven-correct); the real speed wins are the
    #    single eager-load query, the 3s signature timeout, and preferCSSPageSize.
    # One PDF at a time; Chrome closes itself after a quiet spell (browser_pool).
    async with browser_pool.rendering():
        page = None
        try:
            browser = await browser_pool.get_browser()
            page = await browser.newPage()
            await page.setContent(html_content)
            await asyncio.sleep(0.3)

            if formal:  # its built-in fonts load before printing
                await page.evaluate("() => document.fonts.ready.then(() => true)")
            pdf_bytes = await page.pdf(**pdf_options)

            return pdf_bytes

        except Exception as e:
            error_msg = str(e)
            # ✅ AUTO-RETRY: If the browser died mid-request, force a restart and try once more.
            if "Connection is closed" in error_msg or "Connection closed" in error_msg:
                print("⚠️ Browser died mid-render. Forcing restart and retrying...")
                retry_page = None
                try:
                    browser = await browser_pool.get_browser(force_restart=True)
                    retry_page = await browser.newPage()
                    await retry_page.setContent(html_content)
                    await asyncio.sleep(0.3)

                    if formal:
                        await retry_page.evaluate("() => document.fonts.ready.then(() => true)")
                    pdf_bytes = await retry_page.pdf(**pdf_options)
                    return pdf_bytes
                except Exception as retry_err:
                    print(f"❌ PDF retry failed: {retry_err}")
                    import traceback
                    traceback.print_exc()
                    raise retry_err
                finally:
                    if retry_page is not None:
                        try:
                            await retry_page.close()
                        except Exception:
                            pass
        
            # If it's not a connection error, log and raise normally
            print(f"❌ PUPPETEER ERROR: {e}")
            import traceback
            traceback.print_exc()
            raise
        finally:
            if page is not None:
                try:
                    await page.close()
                except Exception:
                    pass
