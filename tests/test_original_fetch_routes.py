"""A kept original opens whichever way Cloudinary filed it.

PDFs uploaded with resource_type="auto" are filed as images, and accounts block
delivering PDFs by default, so the first link may fail. fetch() tries the other
routes and only accepts bytes that match the saved fingerprint.
"""
import asyncio
import hashlib
from types import SimpleNamespace

from app.core.config import get_settings
from app.services import contract_originals as co

PDF = b"%PDF-1.4 the original"


def _original(data=PDF):
    base = get_settings().public_url_base.rstrip("/")
    return SimpleNamespace(
        id=7,
        file_url=f"{base}/api/v1/files/tenant_1/contract/abc.pdf",
        sha256=hashlib.sha256(data).hexdigest(),
    )


def _run(monkeypatch, answers):
    links = [(name, f"https://cloud/{name}") for name in answers]
    monkeypatch.setattr(co, "_cloud_links", lambda relative: links)
    monkeypatch.setattr(co, "_read_url", lambda url: answers[url.rsplit("/", 1)[-1]])
    return asyncio.run(co.fetch(_original()))


def test_a_later_route_opens_the_original_when_the_first_fails(monkeypatch):
    assert _run(monkeypatch, {"signed-raw": None, "download-image": PDF}) == PDF


def test_bytes_that_do_not_match_the_fingerprint_are_never_served(monkeypatch):
    assert _run(monkeypatch, {"signed-raw": b"something else", "download-image": b"also wrong"}) is None


def test_the_first_matching_route_wins(monkeypatch):
    assert _run(monkeypatch, {"signed-raw": PDF, "download-image": b"wrong"}) == PDF


def test_cloud_links_name_every_route(monkeypatch):
    import cloudinary

    cloudinary.config(cloud_name="demo", api_key="1", api_secret="s", secure=True)
    fake = SimpleNamespace(name="cloudinary", signed_url=lambda rel, ttl_seconds=0: "https://res/signed")
    monkeypatch.setattr("app.services.storage.get_backend", lambda: fake)
    names = [name for name, _ in co._cloud_links("tenant_1/contract/abc.pdf")]
    assert names == ["signed-raw", "download-image", "download-raw", "signed-image"]
    links = dict(co._cloud_links("tenant_1/contract/abc.pdf"))
    assert "rental%2Ftenant_1%2Fcontract%2Fabc" in links["download-image"] or "rental/tenant_1/contract/abc" in links["download-image"]
    assert "/image/authenticated/" in links["signed-image"]


def test_local_disk_gets_no_cloud_links(monkeypatch):
    fake = SimpleNamespace(name="local", signed_url=lambda rel, ttl_seconds=0: None)
    monkeypatch.setattr("app.services.storage.get_backend", lambda: fake)
    assert co._cloud_links("tenant_1/contract/abc.pdf") == []
