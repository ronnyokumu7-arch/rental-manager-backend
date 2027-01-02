"""What each country asks of a company. Kenya first; another country is one more entry here.

Nothing else in the module names a Kenyan document or tax number, so adding a
country doesn't mean hunting through the code.
"""
import re
from dataclasses import dataclass, field


@dataclass(frozen=True)
class CompanyType:
    label: str
    # Kinds of document that must be on file before the company can be approved.
    documents: tuple[str, ...]
    needs_registration_number: bool = True


@dataclass(frozen=True)
class CountryRules:
    name: str
    tax_id_label: str
    tax_id_pattern: str
    tax_id_hint: str
    registration_label: str
    documents: dict[str, str]
    types: dict[str, CompanyType] = field(default_factory=dict)

    def tax_id_ok(self, value: str | None) -> bool:
        return bool(value and re.fullmatch(self.tax_id_pattern, value))


KENYA = CountryRules(
    name="Kenya",
    tax_id_label="KRA PIN",
    tax_id_pattern=r"[A-Z]\d{9}[A-Z]",
    tax_id_hint="A KRA PIN is a letter, 9 digits and a letter, like P051234567X.",
    registration_label="Registration number",
    documents={
        "incorporation_certificate": "Certificate of incorporation",
        "cr12": "CR12 (directors and shareholders)",
        "business_registration": "Business registration certificate",
        "ngo_registration": "NGO registration certificate",
        "official_letter": "Official letter",
        "tax_certificate": "KRA PIN certificate",
    },
    types={
        "limited": CompanyType("Limited company", ("incorporation_certificate", "cr12", "tax_certificate")),
        "sole_proprietor": CompanyType("Sole proprietor", ("business_registration", "tax_certificate")),
        "partnership": CompanyType("Partnership", ("business_registration", "tax_certificate")),
        "ngo": CompanyType("NGO", ("ngo_registration", "tax_certificate")),
        "government": CompanyType("Government", ("official_letter", "tax_certificate"), needs_registration_number=False),
    },
)

COUNTRIES = {"KE": KENYA}
DEFAULT_COUNTRY = "KE"


def rules_for(country: str | None) -> CountryRules:
    return COUNTRIES.get(country or DEFAULT_COUNTRY, KENYA)
