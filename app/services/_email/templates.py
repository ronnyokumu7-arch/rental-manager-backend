"""The shared email layout, and small parts for email bodies.

Built the way email apps expect: tables and inline styles, so Gmail, Outlook, Apple Mail
and phones all show the same thing (they drop flex layouts, pseudo-elements and most
modern CSS). Light, with its own dark version for apps that show one (Apple Mail,
Outlook); the logo carries its own background so it stays readable in apps that darken
emails themselves (Gmail).

The logo, colours and footer follow the current brand (app/core/brand.py): Rental Garage,
or an agency on its own address such as Royride.
"""
from dataclasses import dataclass
from datetime import datetime
from html import escape
from typing import Iterable, Optional, Sequence

from app.core.brand import Brand, current_brand

#: Rental Garage's own site, linked from emails agencies send through it.
SITE_URL = "https://rentalgarage.co.ke"


@dataclass(frozen=True)
class Agency:
    """The agency an email to its client is sent for: it signs the email, and the footer
    says how to reach it (replies to the email aren't read)."""

    name: str
    phone: Optional[str] = None
    email: Optional[str] = None

# ─── BRAND CONSTANTS ────────────────────────────────────────────
BRAND = {
    "name": "Rental Garage",
    "primary": "#7C3AED",
    "primary_hover": "#6D28D9",
    "secondary": "#D97706",
    "secondary_light": "#FCD34D",
    "ink_primary": "#1C1917",
    "ink_muted": "#57534E",
    "ink_subtle": "#78716C",
    "surface": "#FFFFFF",
    "bg_warm": "#F7F4F0",
    "border": "rgba(44, 38, 32, 0.08)",
    "success": "#065F46",
    "success_bg": "rgba(6, 95, 70, 0.08)",
    "warning": "#92400E",
    "warning_bg": "rgba(146, 64, 14, 0.08)",
    "danger": "#991B1B",
    "danger_bg": "rgba(153, 27, 27, 0.08)",
}

# Layout colours (warm neutrals that match the app).
_FONT = "-apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif"
_PAGE = "#F7F4F0"
_CARD = "#FFFFFF"
_LINE = "#ECE7E0"
_INK = "#1C1917"
_TEXT = "#44403C"
_MUTED = "#78716C"
_FAINT = "#A8A29E"
# The dark version, from the app's dark theme (only for brands with a dark logo).
_D_PAGE = "#0E0C0A"
_D_CARD = "#1A1714"
_D_LINE = "#2E2925"
_D_INK = "#F7F4F0"
_D_TEXT = "#D6D3D1"
_D_MUTED = "#A8A29E"
_D_FAINT = "#78716C"
_D_BOX = "#221E1A"

_NOTICE_TONES = {
    "neutral": ("#F7F4F0", None),  # left bar in the brand accent
    "warning": ("#FFFBEB", "#D97706"),
    "danger": ("#FEF2F2", "#B91C1C"),
    "success": ("#ECFDF5", "#047857"),
}


def _format_currency(amount: str, currency: str = "KES") -> str:
    """'KES 45,000' (or 'KES 45,000.50'). Anything that isn't a number is shown as given."""
    try:
        value = float(str(amount).replace(",", ""))
    except (TypeError, ValueError):
        return f"{currency} {amount}"
    shown = f"{value:,.0f}" if value.is_integer() else f"{value:,.2f}"
    return f"{currency or 'KES'} {shown}"


# ─── BODY PARTS ─────────────────────────────────────────────────


def greeting(name: Optional[str]) -> str:
    """'Hi Ronny,' (first name only), or 'Hi there,'."""
    first = (name or "").strip().split(" ")[0]
    return f"<p>Hi {escape(first) if first else 'there'},</p>"


def facts(rows: Iterable[tuple[str, str]], *, raw_values: bool = False) -> str:
    """Short labelled rows (Device · Where · When), as a tidy box.

    Values are escaped unless raw_values=True (for values that already hold safe HTML).
    Rows with an empty value are left out.
    """
    items = [(label, value) for label, value in rows if value not in (None, "")]
    cells = []
    for i, (label, value) in enumerate(items):
        border = f"border-top: 1px solid {_LINE};" if i else ""
        shown = value if raw_values else escape(str(value))
        cells.append(
            f'<tr><td class="e-line e-muted" style="{border} padding: 12px 16px; width: 38%; font-size: 13px; color: {_MUTED}; '
            f'vertical-align: top;">{escape(label)}</td>'
            f'<td class="e-line e-ink" style="{border} padding: 12px 16px; font-size: 14px; font-weight: 600; color: {_INK}; '
            f'vertical-align: top;">{shown}</td></tr>'
        )
    if not cells:
        return ""
    return (
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" class="e-card" '
        f'style="border-collapse: separate; border: 1px solid {_LINE}; border-radius: 12px; '
        f'margin: 4px 0 24px; background: {_CARD};">' + "".join(cells) + "</table>"
    )


def notice(title: str, text: str, tone: str = "neutral") -> str:
    """A calm box with one message, e.g. 'Wasn't you?' and the one thing to do (safe HTML)."""
    bg, bar = _NOTICE_TONES.get(tone, _NOTICE_TONES["neutral"])
    bar = bar or current_brand().accent
    return (
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" '
        'style="border-collapse: separate; margin: 8px 0 24px;">'
        f'<tr><td class="e-box" style="background: {bg}; border-left: 3px solid {bar}; border-radius: 0 10px 10px 0; '
        'padding: 14px 18px;">'
        f'<div class="e-ink" style="font-size: 14px; font-weight: 700; color: {_INK}; margin: 0 0 4px;">{title}</div>'
        f'<div class="e-text" style="font-size: 14px; line-height: 1.6; color: {_TEXT};">{text}</div>'
        "</td></tr></table>"
    )


def code_box(code: str) -> str:
    """A one-time code, big and easy to copy."""
    return (
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" class="e-card" '
        f'style="border-collapse: separate; border: 1px solid {_LINE}; border-radius: 12px; margin: 4px 0 20px; '
        f'background: {_CARD};"><tr><td align="center" class="e-ink" style="padding: 20px 16px; '
        "font-family: 'SFMono-Regular', Menlo, Consolas, 'Liberation Mono', monospace; font-size: 34px; "
        f'font-weight: 700; letter-spacing: 10px; color: {_INK};">{escape(code)}</td></tr></table>'
    )


def bullet_list(items: Sequence[str]) -> str:
    """A short list with brand-coloured dots (items are safe HTML)."""
    accent = current_brand().accent
    rows = "".join(
        f'<tr><td style="width: 18px; vertical-align: top; padding: 0 0 8px; color: {accent}; font-size: 16px; '
        f'line-height: 1.65;">&bull;</td><td class="e-text" style="padding: 0 0 8px; font-size: 16px; line-height: 1.65; '
        f'color: {_TEXT};">{item}</td></tr>'
        for item in items
    )
    return '<table role="presentation" cellpadding="0" cellspacing="0" style="margin: 0 0 16px;">' + rows + "</table>"


def _button(text: str, url: str, brand: Brand) -> str:
    """A button that works everywhere (Outlook ignores gradients and padding on plain links)."""
    return f"""
                  <table role="presentation" cellpadding="0" cellspacing="0" style="margin: 8px 0 14px;">
                    <tr>
                      <td align="center" bgcolor="{brand.accent}" style="border-radius: 10px; background: {brand.accent};">
                        <a href="{url}" target="_blank"
                           style="display: inline-block; padding: 14px 28px; font-family: {_FONT}; font-size: 15px;
                                  font-weight: 600; line-height: 1; color: #FFFFFF; text-decoration: none;
                                  border-radius: 10px;">{text}</a>
                      </td>
                    </tr>
                  </table>
                  <p class="fallback" style="margin: 0 0 8px; font-size: 12px; line-height: 1.6; color: {_FAINT};">
                    Button not working? Copy this link into your browser:<br>
                    <a href="{url}" class="e-muted" style="color: {_MUTED}; text-decoration: underline; word-break: break-all;">{url}</a>
                  </p>"""


def _logo(brand: Brand, url: str, height: int, width: Optional[int], center: bool = False) -> str:
    """The logo, plus its dark twin (hidden until the mail app shows the dark version)."""
    light = _logo_img(brand, url, height, width, center)
    if not brand.logo_dark_url:
        return light
    dark = _logo_img(brand, brand.logo_dark_url, height, width, center)
    return (
        f'<div class="logo-light">{light}</div>'
        '<!--[if !mso]><!--><div class="logo-dark" style="display: none; max-height: 0; overflow: hidden; '
        f'mso-hide: all;">{dark}</div><!--<![endif]-->'
    )


def _logo_img(brand: Brand, url: str, height: int, width: Optional[int], center: bool) -> str:
    return (
        f'<img src="{url}" alt="{brand.name}" height="{height}"'
        + (f' width="{width}"' if width else "")
        + f' style="height: {height}px; width: auto; border-radius: {brand.logo_radius}px; display: block; '
        f'margin: {"0 auto" if center else "0"}; border: 0; outline: none;">'
    )


def _preheader(text: str) -> str:
    """The inbox preview line: hidden in the email, shown next to the subject.

    The filler stops mail apps pulling body text into the preview after it."""
    if not text:
        return ""
    filler = "&#847;&zwnj;&nbsp;" * 80
    return (
        '<div style="display: none; max-height: 0; max-width: 0; overflow: hidden; mso-hide: all; '
        f'font-size: 1px; line-height: 1px; color: {_PAGE}; opacity: 0;">{escape(text)}{filler}</div>'
    )


# ─── LAYOUT ─────────────────────────────────────────────────────


def _agency_contact(agency: Agency, brand: Brand) -> str:
    """'Questions? Contact Test Agency on +254… or at bookings@….' (safe HTML)."""
    link = f'class="e-muted" style="color: {_MUTED}; text-decoration: underline;"'
    ways = []
    if agency.phone:
        tel = "".join(ch for ch in agency.phone if ch.isdigit() or ch == "+")
        shown = f"{tel[:4]} {tel[4:7]} {tel[7:10]} {tel[10:]}" if tel.startswith("+254") and len(tel) == 13 else agency.phone
        ways.append(f'on <a href="tel:{tel}" {link}>{escape(shown)}</a>')
    if agency.email:
        ways.append(f'at <a href="mailto:{escape(agency.email)}" {link}>{escape(agency.email)}</a>')
    how = " " + " or ".join(ways) if ways else " directly"
    return f"Questions? Contact {escape(agency.name)}{how}. Replies to this email aren't read."


def _dark_css(brand: Brand) -> str:
    """The email's own dark version, for mail apps that show one (Apple Mail, Outlook apps,
    Outlook.com via [data-ogsc]). Gmail apps darken emails themselves and keep the light logo,
    which is why the logos carry their own background."""
    rules = f"""
    .e-page {{ background: {_D_PAGE} !important; }}
    .e-card {{ background: {_D_CARD} !important; border-color: {_D_LINE} !important; }}
    .e-head {{ background: {_D_PAGE} !important; }}
    .e-line {{ border-color: {_D_LINE} !important; }}
    .e-box {{ background: {_D_BOX} !important; }}
    .e-ink, .content strong {{ color: {_D_INK} !important; }}
    .e-text, .content p {{ color: {_D_TEXT} !important; }}
    .e-muted, .content .fallback a {{ color: {_D_MUTED} !important; }}
    .e-faint, .content p.fallback {{ color: {_D_FAINT} !important; }}
    .divider {{ background: {_D_LINE} !important; }}
    .detail-table, .detail-table td {{ border-color: {_D_LINE} !important; }}
    .detail-table td:first-child {{ color: {_D_MUTED} !important; }}
    .detail-table td:last-child {{ color: {_D_INK} !important; }}
    .logo-light {{ display: none !important; }}
    .logo-dark {{ display: block !important; max-height: none !important; overflow: visible !important; }}"""
    outlook = "\n".join(
        "    [data-ogsc] " + line.strip().replace(", .", ", [data-ogsc] .")
        for line in rules.strip().splitlines()
    )
    # Its own <style>: Gmail drops a whole block when a rule in it puzzles it.
    return f"<style>\n  @media (prefers-color-scheme: dark) {{{rules}\n  }}\n{outlook}\n</style>"


def _premium_template(
    title: str,
    body: str,
    footer: str = "",
    cta_text: str = "",
    cta_url: str = "",
    preview_text: str = "",
    signoff: bool = False,
    agency: Optional[Agency] = None,
    after_cta: str = "",
) -> str:
    """The shared email layout.

    title: the one heading. body: HTML (greeting/facts/notice/bullet_list help with the common parts).
    preview_text: the inbox preview line (hidden in the email itself).
    signoff: end with 'The <brand> team' (or 'The <agency> team' when agency is given).
    after_cta: HTML after the button (e.g. "Didn't ask for this? Ignore this email.").
    agency: for emails to an agency's clients. The footer then shows how to reach the agency,
        and, on Rental Garage (not a white-label address), "Sent for <agency> by Rental Garage".
    """
    brand = current_brand()
    name_part, accent_part = brand.wordmark

    if brand.logo_url:
        header_brand = _logo(brand, brand.logo_url, brand.logo_height, brand.logo_width)
    else:
        header_brand = (
            f'<span style="font-family: {_FONT}; font-size: 20px; font-weight: 700; letter-spacing: -0.02em; '
            f'color: {_INK};">{name_part}<span style="color: {brand.accent};">{accent_part}</span></span>'
        )
    if brand.footer_logo_url:
        footer_h = 26 if brand.logo_inset else 18
        footer_w = round((brand.logo_width or 116) * footer_h / brand.logo_height) if brand.logo_width else None
        footer_brand = _logo(brand, brand.footer_logo_url, footer_h, footer_w, center=True)
    else:
        footer_brand = (
            f'<span style="font-size: 13px; font-weight: 700; color: {_TEXT};">{name_part}'
            f'<span style="color: {brand.accent};">{accent_part}</span></span>'
        )

    top_line_image = (
        f"background-image: linear-gradient(90deg, {brand.accent} 0%, {brand.accent_end} 100%);"
        if brand.accent_end
        else ""
    )
    cta_html = _button(cta_text, cta_url, brand) if cta_text and cta_url else ""
    signer = agency.name if agency else brand.name
    signoff_html = f'<p style="margin: 24px 0 0;">The {escape(signer)} team</p>' if signoff else ""
    inset = brand.logo_inset
    header_pad = f"{26 - round(inset * 0.75)}px {40 - inset}px"
    scheme = "light dark" if brand.logo_dark_url else "light only"
    dark_css = _dark_css(brand) if brand.logo_dark_url else ""
    if footer:
        footer_text = footer
    elif agency:
        footer_text = _agency_contact(agency, brand)
    else:
        footer_text = f"This is an automatic email from {brand.name}, so replies to it aren't read."
    sent_by = (
        f'<p class="e-faint" style="margin: 8px 0 0; font-size: 12px; line-height: 1.6; color: {_FAINT};">'
        f"Sent for {escape(agency.name)} by {brand.name}. Run a car hire business? "
        f'<a href="{SITE_URL}" target="_blank" class="e-muted" style="color: {_MUTED}; text-decoration: underline;">'
        f"See how {brand.name} works</a></p>"
        if agency and brand.is_platform
        else ""
    )

    return f"""<!DOCTYPE html>
<html lang="en" xmlns="http://www.w3.org/1999/xhtml">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<meta name="x-apple-disable-message-reformatting">
<meta name="color-scheme" content="{scheme}">
<meta name="supported-color-schemes" content="{scheme}">
<title>{escape(brand.name)}</title>
<style>
  :root {{ color-scheme: {scheme}; supported-color-schemes: {scheme}; }}
  body {{ margin: 0; padding: 0; background: {_PAGE}; -webkit-font-smoothing: antialiased; }}
  table {{ border-collapse: collapse; }}
  img {{ border: 0; line-height: 100%; outline: none; text-decoration: none; }}
  .content p {{ margin: 0 0 16px; font-size: 16px; line-height: 1.65; color: {_TEXT}; }}
  .content strong {{ color: {_INK}; font-weight: 600; }}
  .content a {{ color: {brand.accent}; }}
  .content .fallback {{ font-size: 12px; color: {_FAINT}; }}
  .content .fallback a {{ color: {_MUTED}; }}
  /* Parts older emails use, in the new look */
  .divider {{ height: 1px; background: {_LINE}; margin: 24px 0; font-size: 0; line-height: 0; }}
  .detail-table {{ width: 100%; border-collapse: separate; border: 1px solid {_LINE}; border-radius: 12px;
                   margin: 4px 0 24px; }}
  .detail-table td {{ padding: 12px 16px; font-size: 14px; border-top: 1px solid {_LINE}; vertical-align: top; }}
  .detail-table tr:first-child td {{ border-top: 0; }}
  .detail-table td:first-child {{ width: 38%; font-size: 13px; color: {_MUTED}; font-weight: 400; }}
  .detail-table td:last-child {{ color: {_INK}; font-weight: 600; }}
  .detail-table .total-row td:last-child {{ font-size: 16px; color: {brand.accent}; }}
  .badge {{ display: inline-block; padding: 3px 12px; border-radius: 999px; font-size: 12px; font-weight: 600; }}
  .badge-confirmed, .badge-completed {{ background: #ECFDF5; color: #065F46; }}
  .badge-active {{ background: #EEF2FF; color: #1E40AF; }}
  .badge-pending {{ background: #FFFBEB; color: #92400E; }}
  .badge-cancelled {{ background: #FEF2F2; color: #991B1B; }}
  @media (max-width: 520px) {{
    .shell {{ padding: 0 !important; }}
    .card {{ border-radius: 0 !important; border-left: 0 !important; border-right: 0 !important; }}
    .px {{ padding-left: 24px !important; padding-right: 24px !important; }}
    .title {{ font-size: 22px !important; }}
    .px-logo {{ padding-left: {24 - inset}px !important; padding-right: {24 - inset}px !important; }}
  }}
</style>
{dark_css}
</head>
<body class="e-page" style="margin: 0; padding: 0; background: {_PAGE};">
{_preheader(preview_text)}
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" bgcolor="{_PAGE}" class="e-page" style="background: {_PAGE};">
  <tr>
    <td align="center" class="shell" style="padding: 32px 16px;">
      <table role="presentation" width="600" cellpadding="0" cellspacing="0" style="width: 100%; max-width: 600px;">
        <tr>
          <td>
            <table role="presentation" width="100%" cellpadding="0" cellspacing="0" class="card e-card"
                   style="border-collapse: separate; background: {_CARD}; border: 1px solid {_LINE};
                          border-radius: 16px; overflow: hidden;">
              <tr>
                <td height="4" bgcolor="{brand.accent}"
                    style="height: 4px; font-size: 0; line-height: 0; background: {brand.accent}; {top_line_image}">&nbsp;</td>
              </tr>
              <tr>
                <td class="px-logo e-head e-line" bgcolor="{brand.email_header_bg}"
                    style="padding: {header_pad}; background: {brand.email_header_bg}; border-bottom: 1px solid {_LINE};">
                  {header_brand}
                </td>
              </tr>
              <tr>
                <td class="px content e-card" style="padding: 36px 40px; font-family: {_FONT}; font-size: 16px;
                                              line-height: 1.65; color: {_TEXT};">
                  <h1 class="title e-ink" style="margin: 0 0 20px; font-family: {_FONT}; font-size: 24px; line-height: 1.3;
                                           font-weight: 700; letter-spacing: -0.02em; color: {_INK};">{title}</h1>
                  {body}
                  {cta_html}
                  {after_cta}
                  {signoff_html}
                </td>
              </tr>
            </table>
          </td>
        </tr>
        <tr>
          <td align="center" class="px" style="padding: 28px 40px 8px; font-family: {_FONT};">
            {footer_brand}
            <p class="e-muted" style="margin: 12px 0 0; font-size: 12px; line-height: 1.6; color: {_MUTED};">{footer_text}</p>
            {sent_by}
            <p class="e-faint" style="margin: 8px 0 0; font-size: 11px; line-height: 1.6; color: {_FAINT};">
              © {datetime.now().year} {brand.name}. All rights reserved.
            </p>
          </td>
        </tr>
      </table>
    </td>
  </tr>
</table>
</body>
</html>
"""
