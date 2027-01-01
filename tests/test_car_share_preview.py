"""Link-preview pictures for shared cars: 1200×630, small enough for WhatsApp, own agency's photos only."""
import asyncio
import io

from PIL import Image

from app.car_share import preview


def _jpeg(size, colour):
    buf = io.BytesIO()
    Image.new("RGB", size, colour).save(buf, format="JPEG")
    return buf.getvalue()


def _noisy_png(size):
    # A photo-like picture that compresses badly, to prove the size cap holds.
    import os
    img = Image.frombytes("RGB", size, os.urandom(size[0] * size[1] * 3))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def test_only_this_agencys_folder_is_read():
    base = "https://api.example/api/v1/files/"
    assert preview.stored_relative(base + "tenant_4/vehicle/a.jpg", 4) == "tenant_4/vehicle/a.jpg"
    assert preview.stored_relative(base + "tenant_4/vehicle/a.jpg?x=1", 4) == "tenant_4/vehicle/a.jpg"
    assert preview.stored_relative(base + "tenant_5/vehicle/a.jpg", 4) is None
    assert preview.stored_relative(base + "tenant_4/../tenant_5/a.jpg", 4) is None
    assert preview.stored_relative(base + "tenant_4/vehicle/x/a.jpg", 4) is None
    assert preview.stored_relative("https://elsewhere.example/a.jpg", 4) is None


def test_one_cover_fills_the_picture_and_stays_small(monkeypatch):
    photos = {"tenant_1/vehicle/big.png": _noisy_png((1600, 1200))}

    async def fake(relative):
        return photos.get(relative)

    monkeypatch.setattr(preview, "_photo_bytes", fake)
    preview._CACHE.clear()
    out = asyncio.run(preview.preview_jpeg(1, ["/api/v1/files/tenant_1/vehicle/big.png"]))
    img = Image.open(io.BytesIO(out))
    assert img.format == "JPEG" and img.size == (1200, 630)
    assert len(out) <= preview.MAX_BYTES


def test_catalogue_puts_up_to_three_covers_side_by_side(monkeypatch):
    colours = {f"tenant_1/vehicle/{n}.jpg": c for n, c in zip("abcd", [(255, 0, 0), (0, 255, 0), (0, 0, 255), (9, 9, 9)])}

    async def fake(relative):
        return _jpeg((800, 600), colours[relative])

    monkeypatch.setattr(preview, "_photo_bytes", fake)
    preview._CACHE.clear()
    urls = [f"/api/v1/files/{r}" for r in colours]
    img = Image.open(io.BytesIO(asyncio.run(preview.preview_jpeg(1, urls)))).convert("RGB")
    assert img.size == (1200, 630)
    left, middle, right = (img.getpixel((x, 315)) for x in (100, 600, 1100))
    assert left[0] > 200 and middle[1] > 200 and right[2] > 200  # red, green, blue; the 4th is left out


def test_no_readable_photo_gives_none(monkeypatch):
    async def fake(relative):
        return b"not a picture"

    monkeypatch.setattr(preview, "_photo_bytes", fake)
    preview._CACHE.clear()
    assert asyncio.run(preview.preview_jpeg(1, [])) is None
    assert asyncio.run(preview.preview_jpeg(1, ["/api/v1/files/tenant_2/vehicle/a.jpg"])) is None
    assert asyncio.run(preview.preview_jpeg(1, ["/api/v1/files/tenant_1/vehicle/a.jpg"])) is None
