"""Invoice and receipt PDFs: the discount figure, and whose look a document gets.

- A custom total can make a long discount percentage (25.490196 %): at most two decimals.
- Royride is the free tenant (FREE_TENANT_ID, app/core/free_tenant.py): its documents
  always keep its own look, whatever a plan says. Royride's typed logo only on
  app.royride.com and only for that agency, never for one that copies its name.
No database and no browser: the helpers only.
"""
import pytest

from app.core.brand import reset_brand, use_brand_for_request
from app.core.config import get_settings
from app.core.free_tenant import is_free_tenant
from app.services import invoice_pdf
from app.services.document_art import palette

ROYRIDE, OTHER = 1, 2


@pytest.fixture
def free(monkeypatch):
    """FREE_TENANT_ID as Render will have it."""
    monkeypatch.setattr(get_settings(), "free_tenant_id", ROYRIDE)


@pytest.fixture
def no_free(monkeypatch):
    """No FREE_TENANT_ID: local tests, copies of the system, or before it is set."""
    monkeypatch.setattr(get_settings(), "free_tenant_id", None)


def _on(origin, fn, *args):
    token = use_brand_for_request(origin)
    try:
        return fn(*args)
    finally:
        reset_brand(token)


def test_discount_percent_has_at_most_two_decimals():
    assert invoice_pdf._percent("25.490196") == "25.49"
    assert invoice_pdf._percent("10") == "10"
    assert invoice_pdf._percent("12.5") == "12.5"
    assert invoice_pdf._percent("100.000") == "100"


def test_free_tenant_is_only_the_one_set_on_the_server(free):
    assert is_free_tenant(ROYRIDE) and not is_free_tenant(OTHER) and not is_free_tenant(None)


def test_no_agency_is_free_when_not_set(no_free):
    assert not is_free_tenant(ROYRIDE)


def test_royride_logo_goes_by_the_free_tenant_not_the_name(free):
    rr = "https://app.royride.com"
    assert _on(rr, invoice_pdf._document_brand, "ROYRIDE CAR HIRE", ROYRIDE) == "royride"
    # Another agency that calls itself Royride, even on Royride's address: no.
    assert _on(rr, invoice_pdf._document_brand, "ROYRIDE CAR HIRE", OTHER) == "rental-garage"
    # Royride's typed logo only on Royride's own address.
    assert _on("https://app.rentalgarage.co.ke", invoice_pdf._document_brand, "ROYRIDE CAR HIRE", ROYRIDE) == "rental-garage"
    assert _on(None, invoice_pdf._document_brand, "ROYRIDE CAR HIRE", ROYRIDE) == "rental-garage"


def test_before_the_setting_exists_the_name_on_royrides_address_decides(no_free):
    rr = "https://app.royride.com"
    assert _on(rr, invoice_pdf._document_brand, "ROYRIDE CAR HIRE", ROYRIDE) == "royride"
    assert _on(rr, invoice_pdf._document_brand, "SOME OTHER AGENCY", OTHER) == "rental-garage"
    assert _on(None, invoice_pdf._document_brand, "ROYRIDE CAR HIRE", ROYRIDE) == "rental-garage"


def test_royride_always_keeps_its_own_look(free, monkeypatch):
    # Even if a plan gave Rental Garage branded documents, and on any address.
    monkeypatch.setattr(invoice_pdf, "_plan_style", lambda tenant_id: invoice_pdf.PLATFORM_BRAND)
    for origin in ("https://app.royride.com", "https://app.rentalgarage.co.ke", None):
        assert _on(origin, invoice_pdf.document_style, ROYRIDE, "ROYRIDE CAR HIRE") == invoice_pdf.OWN_BRAND
        assert _on(origin, invoice_pdf.document_style, OTHER, "SOME OTHER AGENCY") == invoice_pdf.PLATFORM_BRAND


def test_each_look_has_its_own_colours():
    assert palette("royride")["a"] == "#005B7F"  # Royride Petrol
    assert palette("rental-garage")["a"] == "#22407A"  # Midnight navy
    assert palette("anything-else") == palette("rental-garage")
    for key in ("rental-garage", "royride"):
        assert set(invoice_pdf.THEMES[key]) >= {"main", "soft", "deep", "tint", "tint_line"}
