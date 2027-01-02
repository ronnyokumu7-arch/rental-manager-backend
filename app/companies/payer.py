"""Who a booking's invoices are for: the company that pays, else the client.

Small on purpose (no database, no other app modules), so any screen, paper or history
line can ask. The rules for company trips are in app/companies/booking.py.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Optional


@dataclass(frozen=True)
class Payer:
    name: Optional[str]
    tax_pin: Optional[str] = None
    email: Optional[str] = None
    phone: Optional[str] = None
    client_id: Optional[int] = None
    company_id: Optional[int] = None


def is_company_trip(booking: Any) -> bool:
    return getattr(booking, "company_id", None) is not None


def loaded_company(booking: Any) -> Optional[Any]:
    """The booking's company when it is in memory (it loads with every booking). Never a query."""
    return getattr(booking, "__dict__", {}).get("company")


def _contact(company: Any, role: str) -> Optional[Any]:
    return next((c for c in company.contacts if c.role == role), None)


def payer(booking: Any, client: Any) -> Payer:
    """Who the booking's invoices are for: the company, else the client."""
    if not is_company_trip(booking):
        return Payer(
            name=getattr(client, "full_name", None), tax_pin=getattr(client, "tax_pin", None),
            email=getattr(client, "email", None), phone=getattr(client, "phone", None),
            client_id=getattr(client, "id", None),
        )
    company = loaded_company(booking)
    if company is None:       # never the driver's name on the company's papers
        return Payer(name="Corporate client", company_id=booking.company_id)
    # Bills go to the finance contact, else the company's admin, else the company's own details.
    people = [_contact(company, role) for role in ("finance", "admin")]
    first = lambda field: next((v for p in (*people, company) if p and (v := getattr(p, field))), None)
    return Payer(name=company.name, tax_pin=company.tax_id, email=first("email"), phone=first("phone"),
                 company_id=company.id)


def order_label(booking: Any) -> Optional[str]:
    """"LPO 4471" for the papers, however the number was typed ("4471" or "LPO 4471")."""
    number = getattr(booking, "company_order_number", None)
    if not number:
        return None
    return number if number.lower().startswith("lpo") else f"LPO {number}"
