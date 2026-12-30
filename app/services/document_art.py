"""The signature line-work on invoices and receipts (user request 2026-12-30).

Security-print style patterns, like the fine guilloche lines on KRA documents,
but our own: a woven ribbon of hairlines across the top and bottom edges and a
lace rosette seal that carries the document's status.

Each pattern is drawn from the document's own number, so no two documents look
quite the same; the same document always draws the same pattern. It is
decoration that is hard to copy by hand, not a security check: nothing here
claims a document is genuine.

Everything is plain SVG (vector), so the lines stay sharp when printed.
"""
from __future__ import annotations

import hashlib
import math
import random
import secrets
from html import escape

GOLD = "#C8962E"

# The line-work's two strand colours, per brand (app/core/brand.py keys): the brand's
# own colour and a lighter one, so the weave shows. The gold thread is shared.
PALETTES = {
    # Rental Garage Midnight navy (frontend globals.css --color-primary)
    "rental-garage": {"a": "#22407A", "b": "#6F8FCC"},
    # Royride Petrol (royride.com)
    "royride": {"a": "#005B7F", "b": "#4FA6CB"},
}

# The seal's colour for each state of the money ("unpaid" and "quotation": the brand's).
TONES = {
    "paid": "#047857",
    "part_paid": "#B45309",
    "overdue": "#B91C1C",
    "void": "#78716C",
}


def palette(key: str) -> dict:
    return PALETTES.get(key, PALETTES["rental-garage"])


def _tone(state: str, key: str) -> str:
    pal = palette(key)
    return TONES.get(state) or (pal["b"] if state == "quotation" else pal["a"])


def _rng(seed: str) -> random.Random:
    return random.Random(int(hashlib.sha256(seed.encode()).hexdigest()[:16], 16))


# Letters and digits that can't be mistaken for each other (no 0/O, 1/I/L).
SEAL_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"


def seal_code() -> str:
    """The document's official seal: new and random for every print, even of the same
    invoice (12 characters, about 60 bits), printed at the foot as XXXX-XXXX-XXXX.
    The line-work is drawn from it too, so each copy's pattern is its own."""
    c = "".join(secrets.choice(SEAL_ALPHABET) for _ in range(12))
    return f"{c[:4]}-{c[4:8]}-{c[8:]}"


def _path(points: list[tuple[float, float]]) -> str:
    return "M" + " L".join(f"{x:.2f},{y:.2f}" for x, y in points)


def band(seed: str, *, height: float = 46.0, bottom: bool = False, brand: str = "rental-garage") -> str:
    """A ribbon of crossing hairlines along the page edge (210 mm wide, `height` mm tall).

    The top ribbon thickens towards the top-right corner; the bottom one is the
    same idea turned round, thickest at the bottom-left.
    """
    r = _rng(seed + (":bottom" if bottom else ":top"))
    W, H = 210.0, height
    f1 = r.uniform(1.05, 1.45)      # slow sweeps across the page
    f2 = r.uniform(2.6, 3.4)        # the faster ripple on top of them
    p1 = r.uniform(0, 2 * math.pi)
    p2 = r.uniform(0, 2 * math.pi)
    twist = r.uniform(0.75, 1.05)   # how far the strands of one family fan out
    lines = 19

    def strand(t: float, sign: int, lift: float = 0.0) -> list[tuple[float, float]]:
        pts = []
        for k in range(0, 107):
            x = -2 + k * 2.0
            u = max(0.0, min(1.0, x / W))
            centre = H * (0.70 - 0.40 * u) + lift
            amp = H * (0.10 + 0.16 * u)
            y = (
                centre
                + amp * math.sin(2 * math.pi * f1 * u + p1 + sign * (t - 0.5) * math.pi * twist)
                + H * 0.045 * math.sin(2 * math.pi * f2 * u + p2 + t * 2 * math.pi)
                + (t - 0.5) * H * (0.10 + 0.22 * u)
            )
            pts.append((x, y))
        return pts

    out = []
    pal = palette(brand)
    for fam, (colour, sign) in enumerate(((pal["b"], 1), (pal["a"], -1))):
        for i in range(lines):
            t = i / (lines - 1)
            width = 0.16 if i % 6 else 0.26
            out.append(
                f'<path d="{_path(strand(t, sign))}" stroke="url(#rgBandFade{fam})" '
                f'stroke-width="{width}" fill="none"/>'
            )
    # One gold thread runs through the weave.
    out.append(f'<path d="{_path(strand(0.5, 1, H * 0.01))}" stroke="url(#rgBandGold)" '
               'stroke-width="0.34" fill="none"/>')
    out.append(f'<path d="{_path(strand(0.53, -1, -H * 0.01))}" stroke="url(#rgBandGold)" '
               'stroke-width="0.2" fill="none"/>')

    turn = f' transform="rotate(180 {W / 2} {H / 2})"' if bottom else ""
    defs = (
        "<defs>"
        + "".join(
            f'<linearGradient id="rgBandFade{fam}" gradientUnits="userSpaceOnUse" x1="0" y1="0" x2="{W}" y2="0">'
            # Clear on the left, where the QR, logo and their text sit; strong at the right.
            f'<stop offset="0" stop-color="{c}" stop-opacity="0"/>'
            f'<stop offset="0.36" stop-color="{c}" stop-opacity="0.02"/>'
            f'<stop offset="0.6" stop-color="{c}" stop-opacity="0.22"/>'
            f'<stop offset="1" stop-color="{c}" stop-opacity="0.55"/></linearGradient>'
            for fam, c in enumerate((pal["b"], pal["a"]))
        )
        + f'<linearGradient id="rgBandGold" gradientUnits="userSpaceOnUse" x1="0" y1="0" x2="{W}" y2="0">'
        f'<stop offset="0" stop-color="{GOLD}" stop-opacity="0"/>'
        f'<stop offset="0.42" stop-color="{GOLD}" stop-opacity="0"/>'
        f'<stop offset="0.66" stop-color="{GOLD}" stop-opacity="0.5"/>'
        f'<stop offset="1" stop-color="{GOLD}" stop-opacity="0.9"/></linearGradient>'
        "</defs>"
    )
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {W} {H}" width="{W}mm" height="{H}mm" '
        f'preserveAspectRatio="none" aria-hidden="true">{defs}<g{turn}>{"".join(out)}</g></svg>'
    )


def _rosette(cx: float, cy: float, radius: float, amp: float, petals: int, rings: int,
             colour: str, width: float, opacity: float, phase: float = 0.0) -> str:
    """Overlapping wavy rings: the classic guilloche lace."""
    out = []
    for j in range(rings):
        shift = phase + j * 2 * math.pi / rings
        pts = []
        for k in range(0, 361):
            a = k * 2 * math.pi / 360
            rr = radius + amp * math.sin(petals * a + shift)
            pts.append((cx + rr * math.cos(a), cy + rr * math.sin(a)))
        out.append(f'<path d="{_path(pts)}Z" stroke="{colour}" stroke-width="{width}" '
                   f'stroke-opacity="{opacity}" fill="none"/>')
    return "".join(out)


def seal(seed: str, *, state: str, label: str, sub: str, ring_text: str, brand: str = "rental-garage") -> str:
    """The round status stamp: lace rosette, a ring of fine repeating text, the status inside."""
    r = _rng(seed + ":seal")
    tone = _tone(state, brand)
    petals_out = r.choice((18, 20, 22, 24))
    petals_in = r.choice((9, 10, 11, 12, 13))
    phase = r.uniform(0, math.pi)

    ring_r = 33.2
    circumference = 2 * math.pi * ring_r
    unit = f" {ring_text} •"
    text = (unit * (int(circumference / (len(unit) * 2.05)) + 1)).strip()

    size = 12.5 if len(label) <= 6 else max(7.0, 64.0 / len(label))
    return (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="-50 -50 100 100" aria-hidden="true">'
        f'<circle r="47" fill="{tone}" fill-opacity="0.035"/>'
        + _rosette(0, 0, 42.5, 3.4, petals_out, 7, tone, 0.32, 0.55, phase)
        + f'<circle r="37.6" stroke="{tone}" stroke-width="0.9" fill="#FFFFFF" fill-opacity="0.92"/>'
        f'<circle r="36.2" stroke="{tone}" stroke-width="0.25" fill="none"/>'
        f'<path id="rgSealRing" d="M 0,{ring_r} A {ring_r},{ring_r} 0 1 1 0,{-ring_r} '
        f'A {ring_r},{ring_r} 0 1 1 0,{ring_r}" fill="none"/>'
        f'<text font-family="RG Mono, monospace" font-size="3.3" font-weight="700" fill="{tone}" '
        f'letter-spacing="0.35"><textPath href="#rgSealRing" textLength="{circumference - 2:.1f}" '
        f'lengthAdjust="spacing">{escape(text)}</textPath></text>'
        f'<circle r="29.4" stroke="{tone}" stroke-width="0.25" fill="none"/>'
        + _rosette(0, 0, 21.5, 2.2, petals_in, 6, tone, 0.22, 0.30, phase / 2)
        + f'<circle r="27.6" stroke="{tone}" stroke-width="0.6" fill="none"/>'
        f'<text y="{size * 0.36:.2f}" text-anchor="middle" font-family="RG Sans, sans-serif" '
        f'font-size="{size:.2f}" font-weight="800" letter-spacing="0.6" fill="{tone}">{escape(label)}</text>'
        f'<text y="{size * 0.36 + 7.2:.2f}" text-anchor="middle" font-family="RG Mono, monospace" '
        f'font-size="3.4" font-weight="700" letter-spacing="0.4" fill="{tone}" fill-opacity="0.85">'
        f"{escape(sub)}</text>"
        "</svg>"
    )


def watermark(seed: str, state: str, brand: str = "rental-garage") -> str:
    """A very faint large rosette behind the totals."""
    r = _rng(seed + ":mark")
    tone = _tone(state, brand)
    return (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="-50 -50 100 100" aria-hidden="true">'
        + _rosette(0, 0, 40, 6, r.choice((14, 16, 18)), 9, tone, 0.18, 0.5, r.uniform(0, math.pi))
        + _rosette(0, 0, 24, 4, r.choice((7, 8, 9)), 7, tone, 0.16, 0.4)
        + "</svg>"
    )
