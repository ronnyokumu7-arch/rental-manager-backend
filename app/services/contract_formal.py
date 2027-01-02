"""The Premium contract's look (template premium@1, app/templates/contract_formal.html).

Same words as Classic: the clauses, declarations and agency terms are the agency's
(frozen at signing, app/services/contract_clauses.py); only the presentation is
new. It wears the invoice and receipt look (fonts, the brand's colours, line-work,
the official seal: app/services/invoice_pdf.py and document_art.py), and every page
carries the contract number, version, seal code and "Page x of y" in its footer.

The signing record prints only what the system really holds. Nothing is filled in
for what it doesn't (no signer IP or device yet: that comes with the evidence work).
"""
from __future__ import annotations

from html import escape
from typing import Any, Optional
from urllib.parse import urlsplit

from app.core.brand import app_url
from app.models.contracts import ContractStatus
from app.services import contract_seal, contract_terms, document_art, invoice_pdf
from app.services.invoice_pdf import day, day_time, money

# Where a signed contract's QR leads: the check page on Rental Garage's own website
# (user decision 2026-12-30), for every agency, Royride included. A record kept by
# Rental Garage reads as independent of the agency. Same site as the emails' link
# (app/services/_email/templates.py SITE_URL).
CHECK_SITE = "https://rentalgarage.co.ke"

# Seal and status for each state of the contract.
STATES = {
    "signed": ("paid", "SIGNED", "Signed"),
    "to_sign": ("unpaid", "TO SIGN", "Awaiting signature"),
    "void": ("void", "VOID", "Cancelled"),
}

# What each service changes on the page: the title, who the client is, whether they
# drive (their licence and the mileage matter only then), and the trip's wording.
SERVICES = {
    "selfdrive": {"kicker": "Self-drive rental agreement", "title": "Rental Agreement", "party": "The renter",
                  "party_role": "Renter / Client", "period": "Rental period", "driver_label": "Authorized driver",
                  "renter_drives": True},
    "pro_driver": {"kicker": "Vehicle hire with driver", "title": "Hire Agreement", "party": "The client",
                   "party_role": "Client", "period": "Hire period", "driver_label": "Your driver",
                   "renter_drives": False},
    "airport_transfer": {"kicker": "Airport transfer agreement", "title": "Transfer Agreement", "party": "The client",
                         "party_role": "Client", "period": "The transfer", "driver_label": "Your driver",
                         "renter_drives": False},
    "wedding": {"kicker": "Wedding hire agreement", "title": "Hire Agreement", "party": "The client",
                "party_role": "Client", "period": "Hire period", "driver_label": "Your driver",
                "renter_drives": False},
}
# A service not listed above: neutral words; the licence still shows when it is on file.
OTHER_SERVICE = {"kicker": "Vehicle hire agreement", "title": "Hire Agreement", "party": "The client",
                 "party_role": "Client", "period": "Hire period", "driver_label": "Driver", "renter_drives": True}
DIRECTIONS = {"airport_pickup": "Airport pick-up", "airport_dropoff": "Airport drop-off", "both": "Both ways"}


def transfer_view(transfer: Any, booking: Any) -> Optional[dict]:
    """An airport transfer's flight and places, from its own record."""
    if transfer is None:
        return None
    flight = " ".join(x for x in (getattr(transfer, "airline", None), getattr(transfer, "flight_number", None)) if x)
    return {
        "direction": DIRECTIONS.get(getattr(transfer, "direction", None) or ""),
        "flight": flight or None,
        "terminal": getattr(transfer, "terminal", None),
        "pickup": getattr(transfer, "pickup_location", None) or getattr(booking, "pickup_location", None),
        "drop_off": getattr(transfer, "drop_off_location", None) or getattr(booking, "return_location", None),
    }


# Page margins: the footer lives in the bottom one (pyppeteer footerTemplate).
MARGIN_TOP = "14mm"
MARGIN_BOTTOM = "20mm"


def state_of(contract: Any) -> str:
    if contract.status == ContractStatus.void:
        return "void"
    if contract.signed_by_client or contract.status == ContractStatus.signed:
        return "signed"
    return "to_sign"


def _qr(contract: Any, theme: dict, state: str) -> Optional[dict]:
    """Signed: the public check page, where the genuine versions are kept. Not yet
    signed: the signing link."""
    if state == "signed" and getattr(contract, "check_token", None):
        url = f"{CHECK_SITE}/check/{contract.check_token}"
        title, note = "Scan to check this agreement", "Shows if this copy is genuine and still valid."
    else:
        token = getattr(contract, "share_token", None)
        if not token or state != "to_sign":
            return None
        url = app_url(f"/contracts/view/{token}")
        title, note = "Scan to review and sign", "Opens this agreement on your phone, to sign it."
    return {"svg": invoice_pdf._qr_svg(url, theme["deep"]), "title": title, "note": note, "site": urlsplit(url).netloc}


def context(contract: Any, tenant: Any, profile: Any, shown: dict, terms: dict,
            saved_seal: Optional[str] = None, service: Optional[str] = None,
            transfer: Optional[dict] = None, *, show_version: bool = True) -> dict:
    """What contract_formal.html adds to the contract context. saved_seal: the code
    saved with this version's original (contract_originals), which always wins.
    show_version=False (Premium 2): no version in the seal's ring or the micro-text."""
    agency = (getattr(tenant, "name", None) or getattr(profile, "company_name", None) or "Rental agency").upper()
    brand = invoice_pdf._document_brand(agency, contract.tenant_id)
    theme = invoice_pdf.THEMES[brand]
    state = state_of(contract)
    tone, label, status = STATES[state]
    version = contract.version or 1
    number = contract.contract_number
    price = shown.get("price") or {}
    currency = price.get("currency") or "KES"
    # The seal: only on a signed contract, stamped over the owner's signature. Its code
    # comes from what was signed (contract_seal), so every print of that signed
    # contract carries the same seal, drawing and watermark.
    seal = (saved_seal or contract_seal.code(contract)) if state == "signed" else None
    seed = f"{contract.tenant_id}:{number}:v{version}:{seal or 'draft'}"
    art = {
        "art_top": document_art.band(seed, brand=brand),
        "art_mark": document_art.watermark(seed, tone, brand),
        "art_seal": document_art.seal(seed, state=tone, label=label, sub=day(contract.client_signed_at),
                                      ring_text=f"{agency} · {number} · " + (f"VERSION {version} · " if show_version else "") + f"{seal}",
                                      brand=brand)
        if seal else None,
        "seal_code": seal,
    }
    deposit = invoice_pdf._dec(price.get("deposit"))
    words = SERVICES.get(service or "selfdrive", OTHER_SERVICE)
    hirer = shown.get("hirer")
    if hirer:       # a company hires: the person who signs is its driver or passenger
        role = hirer["person_role"]
        words = {**words, "party": f"The {role}", "party_role": f"{role.capitalize()} for {hirer['name']}"}
    return {
        "service": words,
        "transfer": transfer if service == "airport_transfer" else None,
        "fonts": invoice_pdf._FONTS,
        "platform_wordmark": invoice_pdf._RG_WORDMARK,
        "brand": brand,
        "theme": theme,
        "style": invoice_pdf.OWN_BRAND,
        "state": state,
        "status_text": status,
        "version": version,
        "agency": {
            "name": agency,
            "pin": getattr(profile, "tax_number", None),
            "email": (getattr(profile, "email", None) or "").lower() or None,
            "phone": getattr(profile, "phone", None),
            "address": getattr(profile, "address", None),
            "logo": getattr(profile, "logo_url", None),
        },
        "qr": _qr(contract, theme, state),
        "microtext": f"{agency} • RENTAL AGREEMENT {number} • "
                     + (f"VERSION {version} • " if show_version else "") + "RENTAL GARAGE • ",
        "fmt": {"day": day, "day_time": day_time, "money": money},
        "currency": currency,
        "deposit": money(deposit) if deposit > 0 else None,
        "excess": contract_terms.excess_text(terms),
        "insurer": terms.get("insurer"),
        "cover": contract_terms.COVER_LABELS.get(terms.get("cover") or ""),
        **art,
    }


def footer(ctx: dict, number: str, *, show_version: bool = True) -> str:
    """The line at the foot of every page. Chrome draws it on its own, outside the
    page's styles: everything inline, with the system's fonts. Premium 2 prints no
    version (show_version=False: the check page tells which version a copy is)."""
    agency = escape(ctx["agency"]["name"])
    return (
        '<div style="width:100%;padding:0 16mm;font-family:Arial,\'Liberation Sans\',sans-serif;'
        'font-size:6.6pt;color:#8A847D;-webkit-print-color-adjust:exact;">'
        f'<div style="border-top:0.25mm solid {ctx["theme"]["rule"]};padding-top:2.2mm;'
        'display:flex;justify-content:space-between;align-items:center;">'
        f'<span>{agency} · {escape(ctx["service"]["title"].capitalize())} <b style="color:#44403C">{escape(number)}</b>'
        + (f' · Version {ctx["version"]}' if show_version else "") + "</span>"
        f'<span style="font-family:\'Liberation Mono\',monospace;letter-spacing:0.08em;">'
        + (f'OFFICIAL SEAL {escape(ctx["seal_code"])}' if ctx["seal_code"] else "DRAFT · NOT SIGNED")
        + "</span>"
        '<span>Page <span class="pageNumber"></span> of <span class="totalPages"></span></span>'
        "</div></div>"
    )
