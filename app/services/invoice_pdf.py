"""Invoice and receipt PDFs (redesign 2026-12-30).

One document follows the money:
  - nothing paid      → "Invoice", Unpaid (Overdue once the due date has passed)
  - some paid         → "Invoice", Part paid, with the payments and the balance
  - all paid          → "Receipt", Paid, with every payment and a zero balance
  - voided            → "Invoice", Void
  - quotation         → "Quotation"
The state comes from the amounts, not the stored status word, so invoices whose
status was never moved on from "draft" still read correctly.

A single payment also has its own receipt (generate_payment_receipt_pdf).
The signature line-work is drawn in app/services/document_art.py.
"""
from __future__ import annotations

import asyncio
import base64
import logging
import uuid
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlsplit

import segno

from jinja2 import Environment, FileSystemLoader, select_autoescape
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import timeutils
from app.core.brand import app_url, current_brand
from app.core.config import get_settings
from app.core.free_tenant import is_free_tenant
from app.companies.payer import is_company_trip, order_label, payer
from app.models.bookings import Booking
from app.models.clients import Client
from app.models.drivers import Driver
from app.models.invoices import Invoice, InvoiceStatus
from app.models.payment_gateways.mpesa import MpesaConfig
from app.models.payments import Payment, PaymentStatus
from app.models.tenant_profile import TenantProfile
from app.models.tenants import Tenant
from app.models.vehicles import Vehicle
from app.services import document_art, receipt_originals
from app.services.browser_pool import browser_pool
from app.services.contract_price import price_lines

BASE_DIR = Path(__file__).resolve().parent.parent
ASSETS = BASE_DIR / "templates" / "assets"
template_env = Environment(
    loader=FileSystemLoader(BASE_DIR / "templates"),
    autoescape=select_autoescape(["html", "xml"]),
)

ZERO = Decimal("0")


def _data_uri(path: Path, kind: str) -> str:
    return f"data:{kind};base64," + base64.b64encode(path.read_bytes()).decode()


# Built into the page (not web addresses) so they are there before the PDF is drawn,
# and the PDF looks the same on any server, whatever fonts it has.
_RG_WORDMARK = _data_uri(ASSETS / "rental-garage-wordmark.png", "image/png")
# Fixed weights, not the variable font: Chrome stores variable fonts in a PDF as
# drawn shapes, which print softer and copy badly.
_FONTS = [
    {"family": family, "weight": weight,
     "src": _data_uri(ASSETS / "fonts" / f"{file}-latin-{weight}.woff2", "font/woff2")}
    for family, file, weights in (("RG Sans", "inter", (400, 600, 700, 800)),
                                  ("RG Mono", "jetbrains-mono", (500, 700)))
    for weight in weights
] + [
    # Royride's text logo (as on royride.com and app.royride.com): Figtree Bold, cut to
    # the letters it needs plus the dotless "ı".
    {"family": "RG Wordmark", "weight": 700,
     "src": _data_uri(ASSETS / "fonts" / "figtree-wordmark-700.woff2", "font/woff2")},
]

# Colours of each brand's documents (keys as in app/core/brand.py). The line-work
# strands are in app/services/document_art.py: PALETTES.
THEMES = {
    "rental-garage": {  # Midnight navy
        "main": "#22407A", "soft": "#6F8FCC", "deep": "#142748", "text": "#1B3463",
        "tint": "#F4F7FC", "tint_line": "#DFE6F3", "micro": "#6F8FCC", "rule": "#DCE4F2",
    },
    "royride": {  # Petrol
        "main": "#005B7F", "soft": "#4FA6CB", "deep": "#003A52", "text": "#004A68",
        "tint": "#F1F8FB", "tint_line": "#D3E8F0", "micro": "#4FA6CB", "rule": "#D2E7EF",
    },
}

SHARE_DAYS = 30

METHOD_LABEL = {
    "mpesa": "M-Pesa",
    "airtel_money": "Airtel Money",
    "card": "Card",
    "paypal": "PayPal",
    "bank": "Bank transfer",
    "manual": "Cash",
}
SERVICE_LABEL = {
    "selfdrive": "Self-drive",
    "pro_driver": "With driver",
    "airport_transfer": "Airport transfer",
    "wedding": "Wedding hire",
}
STATE_TEXT = {
    "unpaid": "Unpaid",
    "overdue": "Overdue",
    "part_paid": "Part paid",
    "paid": "Paid",
    "void": "Void",
    "quotation": "Quotation",
}


def _dec(value: Any) -> Decimal:
    return Decimal(str(value or 0))


def money(value: Any) -> str:
    return f"{_dec(value):,.2f}"


def _local(value: Optional[datetime]) -> Optional[datetime]:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timeutils.PLATFORM_TZ)
    return value.astimezone(timeutils.PLATFORM_TZ)


def day(value: Optional[datetime]) -> str:
    v = _local(value)
    return v.strftime("%d/%m/%Y") if v else "—"


def day_time(value: Optional[datetime]) -> str:
    v = _local(value)
    return v.strftime("%d/%m/%Y · %H:%M") if v else "—"


def _percent(value: Any) -> str:
    """At most two decimals: a custom total can make 25.490196 %."""
    return f"{_dec(value).quantize(Decimal('0.01')):f}".rstrip("0").rstrip(".")


# The two looks of every invoice and receipt (document_parts.html):
# - OWN_BRAND: the agency's own: QR in the top corner, the agency's logo alone under the note.
# - PLATFORM_BRAND: "Rental Garage branded": Rental Garage's logo at the top with the
#   agency's name under it, navy line-work, the QR under the note. Saved for the plans
#   (branded documents sold separately); nothing uses it yet: see _plan_style.
OWN_BRAND = "own"
PLATFORM_BRAND = "rental-garage"


def _plan_style(tenant_id: int) -> str:
    """The look the agency's plan gives. Plans decide this later; for now every agency
    gets its own brand."""
    return OWN_BRAND


def document_style(tenant_id: int, agency: str) -> str:
    """Which look this agency's documents get.

    Royride is the one agency that gets everything free (app/core/free_tenant.py), so
    its documents always keep Royride's own look, whatever the plans say.
    """
    if is_free_tenant(tenant_id) or _document_brand(agency, tenant_id) == "royride":
        return OWN_BRAND
    return _plan_style(tenant_id)


def _document_brand(agency: str, tenant_id: int) -> str:
    """Royride's own look only for Royride's documents on Royride's address.

    The address (app/core/brand.py) says which brand a request is for; the agency must
    be the free tenant (FREE_TENANT_ID), so another agency signed in on that address
    never gets Royride's logo. Until that setting exists, the agency name decides.
    """
    brand = current_brand()
    if brand.key != "royride":
        return "rental-garage"
    if get_settings().free_tenant_id is not None:
        return "royride" if is_free_tenant(tenant_id) else "rental-garage"
    return "royride" if agency == brand.name.upper() else "rental-garage"


async def _share_url(invoice: Invoice, db: AsyncSession) -> Optional[str]:
    """The client's invoice page, for the QR code.

    Keeps the link the client already has (see keep_share_link) and makes sure it
    works for 30 days from this print.
    """
    if invoice.status == InvoiceStatus.void:
        return None
    keep_share_link(invoice)
    await db.flush()
    return app_url(f"/invoice/{invoice.share_token}")


def keep_share_link(invoice: Invoice) -> None:
    """The invoice's one client link: printed QR codes and sent links must keep working.

    Keeps a link that still works, makes a new one only when there is none or it has
    run out, and moves the expiry to 30 days from now. Used by the PDF and by "Copy
    Share Link", so neither ever kills a link the client already has.
    """
    now = timeutils.now_utc()
    expires = invoice.share_token_expires_at
    if not invoice.share_token or (expires is not None and expires <= now):
        invoice.share_token = str(uuid.uuid4())
    invoice.share_token_expires_at = now + timedelta(days=SHARE_DAYS)


def _qr_svg(url: str, colour: str) -> str:
    return segno.make(url, error="m").svg_inline(scale=1, border=0, dark=colour, omitsize=True)


def _qr(url: Optional[str], state: str, theme: dict) -> Optional[dict]:
    if not url:
        return None
    title, note = {
        "paid": ("Scan to view online", "Opens this invoice on your phone."),
        "quotation": ("Scan to accept", "Opens the quotation on your phone, to accept it."),
    }.get(state, ("Scan to pay", "Opens this invoice on your phone, with the ways to pay."))
    return {"svg": _qr_svg(url, theme["deep"]), "title": title, "note": note, "site": urlsplit(url).netloc}


def _check_qr(invoice: Invoice, theme: dict) -> dict:
    """A receipt's QR: the public check page on rentalgarage.co.ke (same site as the
    agreement check), where the kept receipts of this invoice and their status are."""
    from app.services.contract_formal import CHECK_SITE

    url = f"{CHECK_SITE}/check/{invoice.check_token}"
    return {
        "svg": _qr_svg(url, theme["deep"]),
        "title": "Scan to check this receipt",
        "note": "Shows if this copy is genuine and still valid.",
        "site": urlsplit(url).netloc,
    }


def money_state(invoice: Invoice) -> str:
    if invoice.status == InvoiceStatus.void:
        return "void"
    if invoice.doc_type == "quotation":
        return "quotation"
    due, paid = _dec(invoice.amount_due), _dec(invoice.amount_paid)
    if invoice.status == InvoiceStatus.paid or (paid > 0 and paid >= due):
        return "paid"
    if paid > 0:
        return "part_paid"
    due_date = _local(invoice.due_date)
    if due_date and due_date.date() < timeutils.now_platform().date():
        return "overdue"
    return "unpaid"


async def _one(db: AsyncSession, model, pk):
    if not pk:
        return None
    return (await db.execute(select(model).where(model.id == pk))).scalars().first()


async def _completed_payments(db: AsyncSession, invoice: Invoice) -> list[Payment]:
    rows = (
        await db.execute(
            select(Payment).where(
                Payment.invoice_id == invoice.id,
                Payment.tenant_id == invoice.tenant_id,
                Payment.status == PaymentStatus.completed,
            )
        )
    ).scalars().all()
    return sorted(rows, key=_when_key)


def _when_key(p: Payment) -> tuple:
    return (p.paid_at or p.created_at, p.id)


def _pay_options(profile: Optional[TenantProfile], mpesa: Optional[MpesaConfig],
                 invoice: Invoice, agency: str) -> list[dict]:
    """How to pay, from the agency's Settings (the older M-Pesa setup as a fallback)."""
    options: list[dict] = []

    def add(label: str, value: Optional[str], detail: Optional[str] = None) -> None:
        if value:
            options.append({"label": label, "value": value, "detail": detail})

    p = profile
    if p is not None:
        add("M-Pesa PayBill", p.mpesa_paybill, f"Account {p.mpesa_paybill_account or invoice.invoice_number}")
        add("M-Pesa Till", p.mpesa_till, "Buy Goods and Services")
        add("Pochi la Biashara", p.mpesa_pochi)
        add("M-Pesa", p.mpesa_number, "Send Money")
        add("Airtel Money", p.airtel_number)
        if p.bank_name and p.bank_account:
            add(p.bank_name, p.bank_account, f"Account name {(p.bank_account_name or agency).upper()}")
    if not options and mpesa is not None:
        if mpesa.method_type == "till":
            add("M-Pesa Till", mpesa.till_number, "Buy Goods and Services")
        else:
            add("M-Pesa PayBill", mpesa.business_shortcode,
                f"Account {mpesa.account_number or invoice.invoice_number}")
    return options


def _lines(invoice: Invoice, booking, vehicle, driver, gross: Decimal) -> list[dict]:
    kind = invoice.invoice_kind
    if kind == "deposit":
        return [{"label": "Security deposit", "detail": "Refundable", "amount": gross}]
    if kind == "extension":
        return [{"label": "Trip extension", "detail": "Extra days on this booking", "amount": gross}]
    if kind == "extras":
        return [{"label": "Additional charges", "detail": None, "amount": gross}]
    if booking is None:
        return [{"label": "Vehicle rental", "detail": None, "amount": gross}]
    # The same breakdown the contract shows.
    return [
        {"label": ln["label"], "detail": ln["detail"], "amount": Decimal(ln["amount"])}
        for ln in price_lines(booking, vehicle, driver, gross)
    ]


def public_price_lines(invoice: Invoice, booking, vehicle, driver) -> list[dict]:
    """The PDF's price lines, for the client's payment page. Only for a booking's own
    invoice: deposits, extra charges and fees are one amount."""
    if booking is None or invoice.invoice_kind != "booking":
        return []
    discount = _dec(invoice.discount_amount) if _dec(invoice.discount_percent) > 0 else ZERO
    return _lines(invoice, booking, vehicle, driver, _dec(invoice.amount_due) + discount)


def _trip(booking, vehicle, client=None) -> Optional[dict]:
    if booking is None:
        return None
    car = " ".join(x for x in (getattr(vehicle, "make", None), getattr(vehicle, "model", None)) if x) or "Vehicle"
    return {
        "car": car,
        "plate": getattr(vehicle, "plate_number", None),
        "service": SERVICE_LABEL.get(booking.service_type or "selfdrive", "Car hire"),
        "start": day_time(getattr(booking, "pickup_at", None) or booking.start_date),
        "end": day_time(getattr(booking, "scheduled_return_at", None) or booking.end_date),
        "pickup": booking.pickup_location,
        "destination": booking.destination,
        "booking_number": booking.booking_number,
        # A company's trip names the person: they drive, or travel with the agency's driver.
        "traveller": getattr(client, "full_name", None) if is_company_trip(booking) else None,
        "traveller_label": "Driver" if (booking.service_type or "selfdrive") == "selfdrive" else "Passenger",
    }


def _art(seed: str, state: str, label: str, sub: str, ring: str, brand: str,
         code: Optional[str] = None) -> dict:
    """The line-work and the official seal; the drawing follows the seal. A receipt
    passes its own code (receipt_originals), the same on every print; anything else
    gets a new seal for every print, so no two copies look the same."""
    code = code or document_art.seal_code()
    seed = f"{seed}:{code}"
    return {
        "art_top": document_art.band(seed, brand=brand),
        "art_bottom": document_art.band(seed, height=26.0, bottom=True, brand=brand),
        "art_seal": document_art.seal(seed, state=state, label=label, sub=sub, ring_text=ring, brand=brand),
        "art_mark": document_art.watermark(seed, state, brand),
        "seal_code": code,
    }


async def _context(invoice: Invoice, db: AsyncSession) -> dict:
    booking = await _one(db, Booking, invoice.booking_id)
    client = await _one(db, Client, booking.client_id) if booking else None
    vehicle = await _one(db, Vehicle, booking.vehicle_id) if booking else None
    driver = await _one(db, Driver, booking.driver_id) if booking else None
    tenant = await _one(db, Tenant, invoice.tenant_id)
    profile = (
        await db.execute(select(TenantProfile).where(TenantProfile.tenant_id == invoice.tenant_id))
    ).scalars().first()
    mpesa = (
        await db.execute(
            select(MpesaConfig).where(
                MpesaConfig.tenant_id == invoice.tenant_id,
                MpesaConfig.is_active == True,  # noqa: E712
            )
        )
    ).scalars().first()

    who = payer(booking, client)
    state = money_state(invoice)
    total = _dec(invoice.amount_due)
    paid = _dec(invoice.amount_paid)
    # Same rule as before: a discount counts when it has a percentage.
    has_discount = _dec(invoice.discount_percent) > 0 and _dec(invoice.discount_amount) > 0
    discount = _dec(invoice.discount_amount) if has_discount else ZERO
    gross = total + discount
    percent = _percent(invoice.discount_percent)

    agency = (getattr(tenant, "name", None) or getattr(profile, "company_name", None) or "Rental agency").upper()
    payments = await _completed_payments(db, invoice)
    # Money that went back to the client from this invoice: shown, and taken off what it paid.
    from app.services.invoice_refunds import paid_back_on_invoice

    paid_back = await paid_back_on_invoice(db, invoice)
    net_paid = paid - sum((b.amount for b in paid_back), ZERO)
    currency = invoice.currency_code or "KES"
    style = document_style(invoice.tenant_id, agency)
    brand = _document_brand(agency, invoice.tenant_id) if style == OWN_BRAND else "rental-garage"
    theme = THEMES[brand]
    is_receipt = state == "paid"
    paid_on = day(invoice.paid_at or (payments[-1].paid_at if payments else None))
    # A paid invoice is a receipt: its own seal code, kept original and check QR.
    receipt_code = receipt_originals.paid_code(invoice, payments) if is_receipt else None
    seal_sub = {
        "paid": paid_on,
        "part_paid": f"{money(max(ZERO, total - paid))} left",
        "overdue": f"Was due {day(invoice.due_date)}",
        "unpaid": f"Due {day(invoice.due_date)}",
        "void": "Cancelled",
        "quotation": f"Valid to {day(invoice.due_date)}",
    }[state]

    return {
        "title": "Quotation" if state == "quotation" else ("Receipt" if is_receipt else "Invoice"),
        "state": state,
        "state_text": STATE_TEXT[state],
        "is_receipt": is_receipt,
        "number": invoice.invoice_number,
        "currency": currency,
        "issued": day(invoice.created_at),
        "due": day(invoice.due_date),
        "paid_on": paid_on if is_receipt else None,
        "agency": {
            "name": agency,
            "pin": getattr(profile, "tax_number", None),
            "email": (getattr(profile, "email", None) or "").lower() or None,
            "phone": getattr(profile, "phone", None),
            "address": getattr(profile, "address", None),
            "website": getattr(profile, "website", None),
            "logo": getattr(profile, "logo_url", None),
        },
        "client": {
            "name": who.name or "Client",
            "pin": who.tax_pin,
            "email": (who.email or "").lower() or None,
            "phone": who.phone,
            # A company's own order number for the trip (LPO).
            "order": order_label(booking),
        },
        "trip": _trip(booking, vehicle, client),
        "lines": [{**ln, "amount": money(ln["amount"])} for ln in _lines(invoice, booking, vehicle, driver, gross)],
        "subtotal": money(gross),
        "discount": money(discount) if has_discount else None,
        "discount_label": f"Discount ({percent}%)" if has_discount else None,
        "discount_reason": invoice.discount_reason if has_discount else None,
        "total": money(total),
        "paid": money(net_paid),
        "has_paid": net_paid > 0,
        "balance": money(max(ZERO, total - net_paid)),
        "payments": [
            {
                # Payment dates without the time: the time is only when someone recorded it,
                # until payments are confirmed by M-Pesa (Daraja) or the bank themselves.
                "date": day(p.paid_at or p.created_at),
                "method": METHOD_LABEL.get(getattr(p.method, "value", p.method), "Payment"),
                "reference": p.reference,
                "amount": money(p.amount),
            }
            for p in payments
        ],
        "paid_back": [
            {
                "date": day(b.paid_at),
                "method": METHOD_LABEL.get(b.method or "", "Refund"),
                "reference": b.reference,
                "amount": money(b.amount),
                "reason": b.reason,
            }
            for b in paid_back
        ],
        "pay_options": (
            _pay_options(profile, mpesa, invoice, agency) if state in ("unpaid", "overdue", "part_paid") else []
        ),
        # The invoice's notes are for the agency (e.g. "Auto-generated for Booking #...");
        # they are never printed on the client's documents.
        "brand": brand,
        "style": style,
        "theme": theme,
        "qr": _check_qr(invoice, theme) if receipt_code else _qr(await _share_url(invoice, db), state, theme),
        "microtext": f"{agency} • {invoice.invoice_number} • {currency} {money(total)} • RENTAL GARAGE • ",
        "fonts": _FONTS,
        "platform_wordmark": _RG_WORDMARK,
        **_art(
            f"{invoice.tenant_id}:{invoice.invoice_number}",
            state,
            STATE_TEXT[state].upper(),
            seal_sub,
            f"{agency} · {invoice.invoice_number} · {currency} {money(total)}",
            brand,
            code=receipt_code,
        ),
        # What generate_invoice_pdf keeps as the original (not used by the template).
        "keep": receipt_code and {
            "payment": None,
            "receipt_no": invoice.invoice_number,
            "seal_code": receipt_code,
            "amount": net_paid,
            "issued_at": invoice.paid_at or (payments[-1].paid_at if payments else None) or invoice.updated_at,
        },
    }


async def _print(html: str) -> bytes:
    page = None
    try:
        browser = await browser_pool.get_browser()
        page = await browser.newPage()
        await page.setContent(html)
        # Let the built-in fonts load before printing.
        await page.evaluate("() => document.fonts.ready.then(() => true)")
        # A long document tightens up, or flows over pages with margins.
        await page.evaluate("() => window.__rgFit ? window.__rgFit() : null")
        await asyncio.sleep(0.1)
        return await page.pdf(
            format="A4",
            printBackground=True,
            margin={"top": "0mm", "right": "0mm", "bottom": "0mm", "left": "0mm"},
        )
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


def render_invoice_html(context: dict) -> str:
    return template_env.get_template("invoice_premium.html").render(**context)


def render_payment_receipt_html(context: dict) -> str:
    return template_env.get_template("payment_receipt.html").render(**context)


async def _keep(db: AsyncSession, invoice: Invoice, context: dict, pdf: bytes) -> None:
    """The first print of a receipt is kept as its original, in this same request."""
    keep = context.get("keep")
    if not keep:
        return
    try:
        async with db.begin_nested():
            await receipt_originals.remember(db, invoice=invoice, pdf=pdf, **keep)
    except Exception:
        # Never stops the download: nothing was kept, so the next print tries again.
        logging.getLogger(__name__).exception("Could not keep the receipt original of invoice %s", invoice.id)


async def generate_invoice_pdf(invoice: Invoice, db: AsyncSession) -> bytes:
    context = await _context(invoice, db)
    pdf = await _print(render_invoice_html(context))
    await _keep(db, invoice, context, pdf)
    return pdf


def invoice_file_name(invoice: Invoice) -> str:
    """Receipt_… once fully paid, otherwise Invoice_… (or Quotation_…)."""
    state = money_state(invoice)
    word = "Quotation" if state == "quotation" else ("Receipt" if state == "paid" else "Invoice")
    return f"{word}_{invoice.invoice_number}.pdf"


async def payment_receipt_context(payment: Payment, invoice: Invoice, db: AsyncSession) -> dict:
    ctx = await _context(invoice, db)
    earlier = [p for p in await _completed_payments(db, invoice) if _when_key(p) < _when_key(payment)]
    before = sum((_dec(p.amount) for p in earlier), ZERO)
    after = before + _dec(payment.amount)
    left = max(ZERO, _dec(invoice.amount_due) - after)
    receipt_no = f"{invoice.invoice_number}-P{len(earlier) + 1}"
    code = receipt_originals.payment_code(invoice, payment)
    kept = await receipt_originals.stored(db, invoice.id, code)
    if kept is not None:
        # Every print of a receipt carries the number it was first issued with.
        receipt_no = kept.receipt_no
    currency = payment.currency_code or ctx["currency"]
    # "PAID" only when this payment clears the bill; a payment that leaves a balance
    # says "RECEIVED", so no one reads a part payment as the whole bill paid.
    settled = left <= 0
    seal_state, seal_word, status = ("paid", "PAID", "Paid in full") if settled else ("part_paid", "RECEIVED", "Part payment")
    agency = ctx["agency"]["name"]
    ctx.update(
        {
            "title": "Receipt",
            "is_receipt": True,
            "state": "paid",
            "receipt_no": receipt_no,
            "payment": {
                "amount": money(payment.amount),
                "currency": currency,
                "method": METHOD_LABEL.get(getattr(payment.method, "value", payment.method), "Payment"),
                "reference": payment.reference,
                "date": day(payment.paid_at or payment.created_at),  # no time: see the payments list above
            },
            "paid_before": money(before),
            "paid_after": money(after),
            "balance_after": money(left),
            "settled": settled,
            "receipt_state": seal_state,
            "receipt_status": status,
            "microtext": f"{agency} • {receipt_no} • {currency} {money(payment.amount)} • RENTAL GARAGE • ",
            "qr": _check_qr(invoice, ctx["theme"]) if code else ctx["qr"],
            "keep": code and kept is None and {
                "payment": payment,
                "receipt_no": receipt_no,
                "seal_code": code,
                "amount": payment.amount,
                "issued_at": payment.paid_at or payment.created_at,
            },
            **_art(
                f"{invoice.tenant_id}:{invoice.invoice_number}:payment:{payment.id}",
                seal_state,
                seal_word,
                day(payment.paid_at or payment.created_at),
                f"{agency} · {receipt_no} · {currency} {money(payment.amount)}",
                ctx["brand"],
                code=code,
            ),
        }
    )
    return ctx


async def generate_payment_receipt_pdf(payment: Payment, invoice: Invoice, db: AsyncSession) -> bytes:
    context = await payment_receipt_context(payment, invoice, db)
    pdf = await _print(render_payment_receipt_html(context))
    await _keep(db, invoice, context, pdf)
    return pdf
