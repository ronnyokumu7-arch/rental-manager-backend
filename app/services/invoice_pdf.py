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
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Optional

from jinja2 import Environment, FileSystemLoader, select_autoescape
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import timeutils
from app.models.bookings import Booking
from app.models.clients import Client
from app.models.drivers import Driver
from app.models.invoices import Invoice, InvoiceStatus
from app.models.payment_gateways.mpesa import MpesaConfig
from app.models.payments import Payment, PaymentStatus
from app.models.tenant_profile import TenantProfile
from app.models.tenants import Tenant
from app.models.vehicles import Vehicle
from app.services import document_art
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
]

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


def _trip(booking, vehicle) -> Optional[dict]:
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
    }


def _art(seed: str, state: str, label: str, sub: str, ring: str) -> dict:
    return {
        "art_top": document_art.band(seed),
        "art_bottom": document_art.band(seed, height=26.0, bottom=True),
        "art_seal": document_art.seal(seed, state=state, label=label, sub=sub, ring_text=ring),
        "art_mark": document_art.watermark(seed, state),
        "pattern_code": document_art.pattern_code(seed),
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

    state = money_state(invoice)
    total = _dec(invoice.amount_due)
    paid = _dec(invoice.amount_paid)
    # Same rule as before: a discount counts when it has a percentage.
    has_discount = _dec(invoice.discount_percent) > 0 and _dec(invoice.discount_amount) > 0
    discount = _dec(invoice.discount_amount) if has_discount else ZERO
    gross = total + discount
    percent = f"{_dec(invoice.discount_percent):.6f}".rstrip("0").rstrip(".")

    agency = (getattr(tenant, "name", None) or getattr(profile, "company_name", None) or "Rental agency").upper()
    payments = await _completed_payments(db, invoice)
    currency = invoice.currency_code or "KES"
    is_receipt = state == "paid"
    paid_on = day(invoice.paid_at or (payments[-1].paid_at if payments else None))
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
            "name": getattr(client, "full_name", None) or "Client",
            "pin": getattr(client, "tax_pin", None),
            "email": (getattr(client, "email", None) or "").lower() or None,
            "phone": getattr(client, "phone", None),
        },
        "trip": _trip(booking, vehicle),
        "lines": [{**ln, "amount": money(ln["amount"])} for ln in _lines(invoice, booking, vehicle, driver, gross)],
        "subtotal": money(gross),
        "discount": money(discount) if has_discount else None,
        "discount_label": f"Discount ({percent}%)" if has_discount else None,
        "discount_reason": invoice.discount_reason if has_discount else None,
        "total": money(total),
        "paid": money(paid),
        "has_paid": paid > 0,
        "balance": money(max(ZERO, total - paid)),
        "payments": [
            {
                "date": day_time(p.paid_at or p.created_at),
                "method": METHOD_LABEL.get(getattr(p.method, "value", p.method), "Payment"),
                "reference": p.reference,
                "amount": money(p.amount),
            }
            for p in payments
        ],
        "pay_options": (
            _pay_options(profile, mpesa, invoice, agency) if state in ("unpaid", "overdue", "part_paid") else []
        ),
        "note": invoice.notes,
        "microtext": f"{agency} • {invoice.invoice_number} • {currency} {money(total)} • RENTAL GARAGE • ",
        "fonts": _FONTS,
        "platform_wordmark": _RG_WORDMARK,
        **_art(
            f"{invoice.tenant_id}:{invoice.invoice_number}",
            state,
            STATE_TEXT[state].upper(),
            seal_sub,
            f"{agency} · {invoice.invoice_number} · {currency} {money(total)}",
        ),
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


async def generate_invoice_pdf(invoice: Invoice, db: AsyncSession) -> bytes:
    return await _print(render_invoice_html(await _context(invoice, db)))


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
    currency = payment.currency_code or ctx["currency"]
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
                "date": day_time(payment.paid_at or payment.created_at),
            },
            "paid_before": money(before),
            "paid_after": money(after),
            "balance_after": money(left),
            "settled": left <= 0,
            "microtext": f"{agency} • {receipt_no} • {currency} {money(payment.amount)} • RENTAL GARAGE • ",
            **_art(
                f"{invoice.tenant_id}:{invoice.invoice_number}:payment:{payment.id}",
                "paid",
                "RECEIVED",
                day(payment.paid_at or payment.created_at),
                f"{agency} · {receipt_no} · {currency} {money(payment.amount)}",
            ),
        }
    )
    return ctx


async def generate_payment_receipt_pdf(payment: Payment, invoice: Invoice, db: AsyncSession) -> bytes:
    return await _print(render_payment_receipt_html(await payment_receipt_context(payment, invoice, db)))
