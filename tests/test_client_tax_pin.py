"""Client KRA PIN: optional, saved without spaces in capitals, anyone may clear it."""
import pytest
from pydantic import ValidationError

from app.core.standard_text import tax_pin
from app.routers.client_portal import PortalProfileUpdate
from app.schemas.client import ClientUpdate


def test_tax_pin_is_tidied():
    assert tax_pin(" a 009 158579k ") == "A009158579K"
    assert tax_pin("   ") is None
    assert tax_pin(None) is None


def test_staff_update_cleans_and_clears():
    assert ClientUpdate(tax_pin="p051 098709h").tax_pin == "P051098709H"
    cleared = ClientUpdate(tax_pin="")
    assert cleared.tax_pin is None and "tax_pin" in cleared.model_fields_set


def test_too_long_is_refused():
    with pytest.raises(ValidationError):
        ClientUpdate(tax_pin="X" * 21)


def test_client_can_set_their_own_pin():
    assert PortalProfileUpdate(tax_pin=" a009158579k").tax_pin == "A009158579K"


def test_client_model_saves_it_tidied():
    from app.models.clients import Client

    assert Client(tax_pin="a 0091 58579 k").tax_pin == "A009158579K"
