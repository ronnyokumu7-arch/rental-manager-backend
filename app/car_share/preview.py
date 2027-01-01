"""The link-preview picture chat apps show for a shared car or catalogue.

WhatsApp drops preview pictures that are too big (roughly over 300 KB) and
Facebook, X, Telegram and LinkedIn all want about 1200×630. So the cover
photo is cut to exactly 1200×630 and saved as a plain JPEG kept under
MAX_BYTES. A catalogue shows up to three covers side by side.

Only photos of the agency that owns the link are read: every stored address
is checked to sit in that agency's own folder before it is opened.
"""
from __future__ import annotations

import asyncio
import io
import logging
import urllib.request
from collections import OrderedDict
from pathlib import Path
from typing import Optional

from PIL import Image, ImageOps

logger = logging.getLogger(__name__)

WIDTH, HEIGHT = 1200, 630
MAX_BYTES = 250_000
GAP = 6  # px between covers in a catalogue picture
QUALITIES = (82, 74, 66, 58, 50)
FETCH_TIMEOUT_S = 8
MAX_SOURCE_BYTES = 12 * 1024 * 1024

# A few finished pictures, so a burst of chat apps fetching the same link is cheap.
# The key holds the photo addresses, so a new cover makes a new picture.
_CACHE: "OrderedDict[str, bytes]" = OrderedDict()
_CACHE_SIZE = 64


def stored_relative(url: str, tenant_id: int) -> Optional[str]:
    """`tenant_X/category/file` of a stored photo, only if it is in this agency's folder."""
    marker = "/files/"
    if marker not in url:
        return None
    relative = url.split(marker, 1)[1].split("?", 1)[0]
    parts = relative.split("/")
    if len(parts) != 3 or parts[0] != f"tenant_{tenant_id}" or ".." in relative or not all(parts):
        return None
    return relative


def _read_link(link: str) -> Optional[bytes]:
    try:
        req = urllib.request.Request(link, headers={"User-Agent": "RentalGarage/1.0"})
        with urllib.request.urlopen(req, timeout=FETCH_TIMEOUT_S) as resp:
            return resp.read(MAX_SOURCE_BYTES + 1)
    except Exception as e:
        # The error kind only: a signed link must never reach the logs.
        logger.info("A shared car photo did not open: %s", type(e).__name__)
        return None


async def _photo_bytes(relative: str) -> Optional[bytes]:
    from app.core.config import get_settings
    from app.services.storage import get_backend

    signed = get_backend().signed_url(relative, ttl_seconds=120)
    if signed:
        data = await asyncio.get_running_loop().run_in_executor(None, _read_link, signed)
    else:
        root = Path(get_settings().uploads_dir).resolve()
        path = (root / relative).resolve()
        try:
            path.relative_to(root)
            data = path.read_bytes() if path.is_file() else None
        except (ValueError, OSError):
            data = None
    if data is None or len(data) > MAX_SOURCE_BYTES:
        return None
    return data


def _open(data: bytes) -> Optional[Image.Image]:
    try:
        img = Image.open(io.BytesIO(data))
        img = ImageOps.exif_transpose(img)
        return img.convert("RGB")
    except Exception:
        return None


def _encode(canvas: Image.Image) -> bytes:
    out = b""
    for quality in QUALITIES:
        buf = io.BytesIO()
        canvas.save(buf, format="JPEG", quality=quality, optimize=True, progressive=True, subsampling="4:2:0")
        out = buf.getvalue()
        if len(out) <= MAX_BYTES:
            break
    return out


def _compose(images: list[Image.Image]) -> bytes:
    """One photo fills the picture; two or three sit side by side with a thin gap."""
    count = len(images)
    canvas = Image.new("RGB", (WIDTH, HEIGHT), (0, 0, 0))
    slot = (WIDTH - GAP * (count - 1)) // count
    x = 0
    for i, img in enumerate(images):
        width = WIDTH - x if i == count - 1 else slot
        canvas.paste(ImageOps.fit(img, (width, HEIGHT), Image.LANCZOS, centering=(0.5, 0.5)), (x, 0))
        x += width + GAP
    return _encode(canvas)


async def preview_jpeg(tenant_id: int, photo_urls: list[str]) -> Optional[bytes]:
    """The preview picture from up to three stored photos, or None if none can be read."""
    relatives = [r for r in (stored_relative(u, tenant_id) for u in photo_urls[:3]) if r]
    if not relatives:
        return None
    key = "|".join(relatives)
    if key in _CACHE:
        _CACHE.move_to_end(key)
        return _CACHE[key]

    opened = []
    for relative in relatives:
        data = await _photo_bytes(relative)
        img = _open(data) if data else None
        if img is not None:
            opened.append(img)
    if not opened:
        return None

    jpeg = await asyncio.get_running_loop().run_in_executor(None, _compose, opened)
    _CACHE[key] = jpeg
    while len(_CACHE) > _CACHE_SIZE:
        _CACHE.popitem(last=False)
    return jpeg
