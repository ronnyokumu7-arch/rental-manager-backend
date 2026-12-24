import asyncio
import base64
from decimal import Decimal
from pathlib import Path
from jinja2 import Environment, FileSystemLoader, select_autoescape
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.invoices import Invoice
from app.models.bookings import Booking
from app.models.clients import Client
from app.models.vehicles import Vehicle
from app.models.drivers import Driver  # ✅ MILESTONE 2
from app.models.tenants import Tenant
from app.models.tenant_profile import TenantProfile
from app.services.browser_pool import browser_pool

BASE_DIR = Path(__file__).resolve().parent.parent
template_env = Environment(
    loader=FileSystemLoader(BASE_DIR / "templates"),
    autoescape=select_autoescape(['html', 'xml'])
)

# Rental Garage's wordmark, for invoices of agencies with no logo of their own. Built
# into the page (not a web address) so it is there before the PDF is drawn.
_RG_WORDMARK = "data:image/png;base64," + base64.b64encode(
    (BASE_DIR / "templates" / "assets" / "rental-garage-wordmark.png").read_bytes()
).decode()


async def generate_invoice_pdf(invoice: Invoice, db: AsyncSession) -> bytes:
    # 1. ASYNC DATA FETCHING
    booking = None
    client = None
    vehicle = None
    driver = None  # ✅ MILESTONE 2

    if invoice.booking_id:
        booking_stmt = select(Booking).where(Booking.id == invoice.booking_id)
        booking = (await db.execute(booking_stmt)).scalars().first()

        if booking:
            if booking.client_id:
                client_stmt = select(Client).where(Client.id == booking.client_id)
                client = (await db.execute(client_stmt)).scalars().first()
            if booking.vehicle_id:
                vehicle_stmt = select(Vehicle).where(Vehicle.id == booking.vehicle_id)
                vehicle = (await db.execute(vehicle_stmt)).scalars().first()

            # ✅ MILESTONE 2: Load driver if assigned
            if booking.driver_id:
                driver_stmt = select(Driver).where(Driver.id == booking.driver_id)
                driver = (await db.execute(driver_stmt)).scalars().first()

    tenant_stmt = select(Tenant).where(Tenant.id == invoice.tenant_id)
    tenant = (await db.execute(tenant_stmt)).scalars().first()

    profile = None
    if tenant:
        profile_stmt = select(TenantProfile).where(TenantProfile.tenant_id == invoice.tenant_id)
        profile = (await db.execute(profile_stmt)).scalars().first()

    # 2. CALCULATE FINANCIALS
    amount_due_decimal = Decimal(invoice.amount_due or 0)
    amount_due = float(amount_due_decimal)
    amount_paid = float(invoice.amount_paid) if invoice.amount_paid else 0.0
    balance = amount_due - amount_paid
    discount_percent = Decimal(invoice.discount_percent or 0)
    has_discount = discount_percent > 0
    discount_amount = (
        Decimal(invoice.discount_amount or 0) if has_discount else Decimal("0.00")
    )
    gross_total = amount_due_decimal + discount_amount
    discount_percent_display = f"{discount_percent:.6f}".rstrip("0").rstrip(".")
    is_extension_invoice = invoice.invoice_kind == "extension"

    # ✅ PHASE 1: Read snapshot fields directly from the booking (source of truth).
    # No re-pricing, no config table lookup, no day-math duplication.
    rental_days = 1
    daily_rate = 0.0
    driver_total = Decimal("0.00")
    additional_fees = Decimal("0.00")

    if booking:
        # Locked day count (Phase 1 bookings) or legacy fallback
        rental_days = (
            booking.billable_days
            if booking.billable_days is not None
            else (booking.end_date - booking.start_date).days + 1
        )
        rental_days = max(1, rental_days)

        # Effective rate (booking snapshot → vehicle fallback)
        if booking.daily_rate:
            daily_rate = float(booking.daily_rate)
        elif vehicle and vehicle.daily_rate:
            daily_rate = float(vehicle.daily_rate)

        additional_fees = sum(
            Decimal(str(fee or 0))
            for fee in (booking.delivery_fee, booking.toll_fees, booking.parking_fees)
        )
        # Keep flat booking fees out of the driver portion of the breakdown.
        pricing_total = booking.computed_total or booking.total_amount
        if pricing_total and booking.daily_rate:
            vehicle_subtotal = Decimal(str(booking.daily_rate)) * rental_days
            driver_total = max(
                Decimal("0.00"),
                Decimal(str(pricing_total)) - vehicle_subtotal - additional_fees,
            )

    if is_extension_invoice:
        daily_rate = 0.0
        driver_total = Decimal("0.00")
        additional_fees = Decimal("0.00")

    rental_subtotal = gross_total if is_extension_invoice else gross_total - additional_fees

    # ✅ PHASE 1 driver fee breakdown — self-drive has no overtime/accommodation
    driver_fees_breakdown = {
        "driver_daily": driver_total,       # self-drive: all driver fees roll into daily
        "driver_overtime": Decimal("0.00"),
        "driver_accommodation": Decimal("0.00"),
        "driver_total": driver_total,
    }

    # 3. PREPARE CONTEXT
    context = {
        "invoice": invoice,
        "booking": booking,
        "client": client,
        "vehicle": vehicle,
        "driver": driver,  # ✅ MILESTONE 2
        "tenant": tenant,
        "tenant_profile": profile,
        "amount_due": amount_due,
        "amount_paid": amount_paid,
        "balance": balance,
        "rental_days": rental_days,
        "daily_rate": daily_rate,
        "rental_subtotal": float(rental_subtotal),
        "gross_total": float(gross_total),
        "discount_percent": float(discount_percent),
        "discount_percent_display": discount_percent_display,
        "discount_amount_display": float(discount_amount),
        "is_extension_invoice": is_extension_invoice,
        "has_discount": has_discount,
        "driver_fees": driver_fees_breakdown,  # ✅ MILESTONE 2
        "platform_wordmark": _RG_WORDMARK,
    }

    # 4. RENDER HTML
    template = template_env.get_template("invoice_premium.html")
    html_content = template.render(**context)

    # 5. GENERATE PDF WITH BROWSER POOL (Puppeteer)
    page = None
    try:
        browser = await browser_pool.get_browser()
        page = await browser.newPage()
        await page.setContent(html_content)
        await asyncio.sleep(0.3)

        pdf_bytes = await page.pdf(
            format='A4',
            printBackground=True,
            margin={'top': '0mm', 'right': '0mm', 'bottom': '0mm', 'left': '0mm'}
        )

        return pdf_bytes

    except Exception as e:
        print(f"❌ INVOICE PDF ERROR: {e}")
        import traceback
        traceback.print_exc()
        raise
    finally:
        if page is not None:
            try:
                await page.close()
            except Exception:
                pass
