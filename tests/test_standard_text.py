"""Agency names in capitals, people's names as John Doe, emails in small letters, websites as www.website.com."""
import importlib.util
from pathlib import Path

import pytest

import app.main  # noqa: F401  (loads every model so mappers can be built)
from app.core.standard_text import capital_name, person_name, standard_email, standard_website
from app.models.agency_requests import AgencyRequest
from app.models.bookings import Booking
from app.models.clients import Client
from app.models.drivers import Driver
from app.models.platform_settings import PlatformSettings
from app.models.quotations import Quotation
from app.models.tenant_profile import TenantProfile
from app.models.tenants import Tenant
from app.models.users import User
from app.partners.models import Partner


@pytest.mark.parametrize(
    "typed, saved",
    [
        ("Savanna wheels car hire", "SAVANNA WHEELS CAR HIRE"),
        ("  willz &  Wheels ", "WILLZ & WHEELS"),
        ("ROYRIDE CAR HIRE", "ROYRIDE CAR HIRE"),
        ("", ""),
        (None, None),
    ],
)
def test_agency_names_are_capitals(typed, saved):
    assert capital_name(typed) == saved


@pytest.mark.parametrize(
    "typed, saved",
    [
        ("john doe", "John Doe"),
        ("JOHN  KAMAU   otieno", "John Kamau Otieno"),
        ("mary-jane o'neil", "Mary-Jane O'Neil"),
        ("j. k. wanjiru", "J. K. Wanjiru"),
        ("ÉLODIE dupont", "Élodie Dupont"),
        ("John Doe", "John Doe"),
        ("", ""),
        (None, None),
    ],
)
def test_people_names_start_with_capitals(typed, saved):
    assert person_name(typed) == saved


@pytest.mark.parametrize(
    "typed, saved",
    [
        ("Amina@Gmail.COM", "amina@gmail.com"),
        ("  ROYRIDE.KE@GMAIL.COM ", "royride.ke@gmail.com"),
        ("already@lower.co.ke", "already@lower.co.ke"),
        (None, None),
    ],
)
def test_emails_are_small_letters(typed, saved):
    assert standard_email(typed) == saved


@pytest.mark.parametrize(
    "typed, saved",
    [
        ("http://willzandwheels.com", "www.willzandwheels.com"),
        ("https://savannawheels.co.ke/", "www.savannawheels.co.ke"),
        ("Savannawheels.CO.KE", "www.savannawheels.co.ke"),
        ("WWW.Royride.com", "www.royride.com"),
        ("www.royride.com", "www.royride.com"),
        ("https://www.royride.com/fleet/", "www.royride.com/fleet"),
        ("royride.com/Fleet?ref=Ads", "www.royride.com/Fleet?ref=Ads"),
        ("book.royride.co.ke", "book.royride.co.ke"),
        ("https://app.royride.com", "app.royride.com"),
        ("shop.example.com.au", "shop.example.com.au"),
        ("  ", None),
        ("", None),
        (None, None),
        ("not a website", "not a website"),
        ("localhost", "localhost"),
    ],
)
def test_websites_are_www_form(typed, saved):
    assert standard_website(typed) == saved


def test_every_model_saves_the_standard_form():
    tenant = Tenant(name="savanna wheels", email="Hello@Savanna.CO.KE", admin_email="Amina@Savanna.co.ke")
    assert (tenant.name, tenant.email, tenant.admin_email) == (
        "SAVANNA WHEELS", "hello@savanna.co.ke", "amina@savanna.co.ke",
    )
    profile = TenantProfile(company_name="savanna wheels", email="Info@Savanna.co.ke", website="HTTPS://Savanna.co.ke/")
    assert (profile.company_name, profile.email, profile.website) == (
        "SAVANNA WHEELS", "info@savanna.co.ke", "www.savanna.co.ke",
    )
    request = AgencyRequest(agency_name="new agency ltd", email="Boss@NewAgency.com")
    assert (request.agency_name, request.email) == ("NEW AGENCY LTD", "boss@newagency.com")
    assert User(email="Staff@Agency.COM").email == "staff@agency.com"
    assert Client(email="Client@Gmail.COM").email == "client@gmail.com"
    assert Driver(email="Driver@Gmail.COM").email == "driver@gmail.com"
    assert Quotation(client_email="Q@Gmail.COM").client_email == "q@gmail.com"
    assert Partner(email="Partner@Gmail.COM").email == "partner@gmail.com"
    assert PlatformSettings(platform_email="Team@RentalGarage.co.ke").platform_email == "team@rentalgarage.co.ke"


def test_every_model_saves_people_names_as_john_doe():
    assert User(full_name="amina OTIENO").full_name == "Amina Otieno"
    assert Tenant(admin_name="AMINA otieno").admin_name == "Amina Otieno"
    assert AgencyRequest(contact_name="peter  mwangi").contact_name == "Peter Mwangi"
    client = Client(
        first_name="john", last_name="DOE", full_name="john DOE",
        driver_full_name="sam kip", next_of_kin_name="jane doe",
    )
    assert (client.first_name, client.last_name, client.full_name, client.driver_full_name, client.next_of_kin_name) == (
        "John", "Doe", "John Doe", "Sam Kip", "Jane Doe",
    )
    assert Driver(full_name="brian ODHIAMBO").full_name == "Brian Odhiambo"
    assert Quotation(client_name="grace w").client_name == "Grace W"
    assert Partner(full_name="faith  njeri").full_name == "Faith Njeri"
    assert Booking(client_driver_name="tom mboya").client_driver_name == "Tom Mboya"


def test_later_changes_are_standardised_too():
    tenant = Tenant(name="first")
    tenant.name = "Renamed agency"
    tenant.admin_email = "NEW.Admin@Gmail.com"
    assert (tenant.name, tenant.admin_email) == ("RENAMED AGENCY", "new.admin@gmail.com")


def _migration():
    path = next(Path(__file__).resolve().parents[1].glob("alembic/versions/b7d9f1a3c5e8_*.py"))
    spec = importlib.util.spec_from_file_location("standard_text_migration", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_migration_rules_match_the_app():
    m = _migration()
    for value in ("Savanna Wheels", "  a  b ", "ROYRIDE"):
        assert m.capital_name(value) == capital_name(value)
    for value in ("john DOE", "mary-jane o'neil", "  a  b ", "Élodie", "", None):
        assert m.person_name(value) == person_name(value)
    for value in ("A@B.COM", " x@y.co.ke "):
        assert m.standard_email(value) == standard_email(value)
    for value in ("http://a.com/", "Book.A.co.ke", "a.co.ke", "x", "", None):
        assert m.standard_website(value) == standard_website(value)


def test_migration_never_breaks_on_old_duplicates():
    m = _migration()
    # Two staff accounts that differ only in capitals: the first is rewritten, the second kept.
    rows = [(1, None, "Amina@Gmail.com"), (2, None, "AMINA@gmail.com"), (3, None, "other@gmail.com")]
    changes, kept = m.plan_changes(rows, "email", 255, "platform")
    assert changes == [(1, "Amina@Gmail.com", "amina@gmail.com")]
    assert kept == [(2, None, "AMINA@gmail.com", "amina@gmail.com")]


def test_migration_client_duplicates_count_per_agency():
    m = _migration()
    # The same client email in two agencies is fine; inside one agency it is kept as it is.
    rows = [(1, 7, "Jo@Mail.com"), (2, 8, "JO@mail.com"), (3, 7, "jo@MAIL.com")]
    changes, kept = m.plan_changes(rows, "email", 255, "agency")
    assert [c[0] for c in changes] == [1, 2]
    assert [k[0] for k in kept] == [3]


def test_migration_skips_values_already_standard_or_too_long():
    m = _migration()
    rows = [(1, None, "ROYRIDE"), (2, None, "a" * 10)]
    changes, kept = m.plan_changes(rows, "name", 5, None)
    assert changes == [] and kept == []
