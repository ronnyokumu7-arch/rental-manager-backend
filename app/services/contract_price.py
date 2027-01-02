"""What a booking contract says: the price as it is really charged, and who,
which car and which dates it covers (user decisions 2026-12-29).

  - The total is what the client is invoiced for the booking (discounts, custom
    totals and extra days included), not the booking's list price. No invoice
    yet: the live quotation, else the booking's price.
  - The deposit is shown on its own (it goes back to the client). Charges added
    when the car comes back, and cancellation fees, stay on their own invoices.
  - An unsigned contract shows the booking as it is now. Signing saves all of it
    on the contract (signed_terms["snapshot"]), so a signed contract always reads
    as it was signed. Later changes only show in a new version
    (app/services/contract_versions.py).
"""
from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal, ROUND_HALF_UP
from types import SimpleNamespace
from typing import Any, Iterable, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.companies.terms import hirer as company_hirer
from app.core import timeutils
from app.models.bookings import Booking
from app.models.clients import Client
from app.models.drivers import Driver
from app.models.invoices import Invoice, InvoiceStatus
from app.models.vehicles import Vehicle
from app.services import chauffeur

ZERO = Decimal("0")
CENT = Decimal("0.01")
SNAPSHOT = "snapshot"

# The invoices that make up the booking's price.
PRICE_KINDS = ("booking", "extension")

CLIENT_FIELDS = ("full_name", "id_number", "phone", "dl_number", "email", "dl_expiry",
                 "residential_address", "next_of_kin_name", "next_of_kin_phone")
VEHICLE_FIELDS = ("id", "make", "model", "year", "plate_number", "vin", "insurance_number", "current_mileage",
                  "insurance_expiry")
DRIVER_FIELDS = ("full_name", "phone", "id_number", "dl_number", "dl_expiry", "status")
BOOKING_FIELDS = ("booking_number", "pickup_location", "return_location", "destination")
# Moves by itself, so it is no reason for a new version. The insurance expiry is shown
# as signed, but a renewal mid-trip doesn't ask the client to sign again (and contracts
# signed before it was kept have none, which must not read as a change either).
VOLATILE = {"vehicle": ("current_mileage", "insurance_expiry"), "driver": ("status",)}


def _dec(value: Any) -> Decimal:
    return Decimal(str(value or 0)).quantize(CENT, rounding=ROUND_HALF_UP)


def _money(value: Decimal) -> str:
    return f"{value:,.2f}".replace(".00", "")


# ---------------------------------------------------------------- the price
def _fees(booking: Any) -> list[tuple[str, Decimal]]:
    """The extra fees agreed with the booking (some services keep them in service_details)."""
    details = getattr(booking, "service_details", None) or {}

    def fee(column: str) -> Decimal:
        return _dec(getattr(booking, column, 0)) or _dec(details.get(column))

    found = [
        ("Delivery", _dec(getattr(booking, "delivery_fee", 0))),
        ("Tolls", fee("toll_fees")),
        ("Parking", fee("parking_fees")),
        ("Driver accommodation", _dec(details.get("accommodation_fee"))),
        ("Decoration", _dec(details.get("decoration_fee"))),
        ("Priority booking", _dec(details.get("priority_booking_fee"))),
        ("Fuel", _dec(details.get("fuel_fee"))),
    ]
    return [(label, amount) for label, amount in found if amount > 0]


def price_lines(booking: Any, vehicle: Any, driver: Any, gross: Decimal) -> list[dict]:
    """Lines that always add up to `gross` (the price before any discount)."""
    days = max(1, int(getattr(booking, "billable_days", None)
                      or (booking.end_date - booking.start_date).days + 1))
    rate = _dec(getattr(booking, "daily_rate", None) or getattr(vehicle, "daily_rate", None))
    service = getattr(booking, "service_type", None) or "selfdrive"
    base = rate * days
    if base <= 0:
        return [{"label": "Vehicle rental", "detail": None, "amount": str(gross)}]

    label = {"pro_driver": "Vehicle with driver", "airport_transfer": "Airport transfer",
             "wedding": "Wedding hire"}.get(service, "Vehicle rental")
    detail = f"{days} {'day' if days == 1 else 'days'} × {_money(rate)}" if service == "selfdrive" else None
    lines = [(label, detail, base)]
    rest = gross - base

    details = getattr(booking, "service_details", None) or {}
    if service == "pro_driver" and details.get("driver_rate") is not None:
        return _chauffeur_lines(booking, days, rate, _dec(details["driver_rate"]), gross)

    if service == "selfdrive" and driver is not None:
        kind = getattr(driver, "employment_type", None)
        daily = _dec(getattr(driver, "daily_fee", 0))
        # A client's own driver costs the agency nothing.
        if daily > 0 and getattr(kind, "value", kind) != "client" and rest >= daily * days:
            lines.append(("Driver", f"{days} {'day' if days == 1 else 'days'} × {_money(daily)}", daily * days))
            rest -= daily * days

    fees = _fees(booking)
    # Exactly the rental was charged: the fees were left out of the price.
    if rest != 0:
        for name, amount in fees:
            lines.append((name, None, amount))
            rest -= amount
    if rest > 0 and service != "selfdrive":
        lines.append(("Extra hours and services", None, rest))
    elif rest > 0:
        # A price typed higher than the rate on file is simply the rental price
        # (user decision 2027-01-01): no "adjustment" line for the client to query.
        # The per-day rate shows only when it comes out in whole shillings.
        label, _detail, amount = lines[0]
        charged = amount + rest
        per_day = charged / days
        plural = "day" if days == 1 else "days"
        detail = f"{days} {plural} × {_money(per_day)}" if per_day == per_day.to_integral_value() else f"{days} {plural}"
        lines[0] = (label, detail, charged)
    elif rest != 0:
        lines.append(("Price adjustment", None, rest))
    return [{"label": a, "detail": b, "amount": str(c)} for a, b, c in lines]


def _chauffeur_lines(booking: Any, days: int, car_rate: Decimal, driver_rate: Decimal, gross: Decimal) -> list[dict]:
    """A chauffeur booking priced per day (app/services/chauffeur.py): the car and the
    driver each per day, then the add-ons. The booking's daily_rate is the car's rate."""
    plural = "day" if days == 1 else "days"
    lines = [("Car", f"{days} {plural} × {_money(car_rate)}", car_rate * days)]
    if driver_rate > 0:
        lines.append(("Driver", f"{days} {plural} × {_money(driver_rate)}", driver_rate * days))
    details = getattr(booking, "service_details", None) or {}
    try:
        hours, nights = chauffeur.counts(details)
    except ValueError:
        hours, nights = 0, 0
    overtime = _dec(details.get("overtime_rate")) if details.get("overtime_rate") not in (None, "") else None
    night = _dec(details.get("night_rate"))
    if hours and overtime:
        lines.append(("Extra hours", f"{hours} {'hour' if hours == 1 else 'hours'} × {_money(overtime)}",
                      overtime * hours))
    if nights and night > 0:
        lines.append(("Driver nights away", f"{nights} {'night' if nights == 1 else 'nights'} × {_money(night)}",
                      night * nights))
    rest = gross - sum(line[2] for line in lines)
    for name, amount in _fees(booking):
        if rest <= 0:
            break
        lines.append((name, None, amount))
        rest -= amount
    if rest > 0 and hours and overtime is None:
        lines.append(("Extra hours", f"{hours} {'hour' if hours == 1 else 'hours'}", rest))
    elif rest > 0:
        # A price typed higher is the car's price (user decision 2027-01-01).
        label, _detail, amount = lines[0]
        charged = amount + rest
        per_day = charged / days
        detail = f"{days} {plural} × {_money(per_day)}" if per_day == per_day.to_integral_value() else f"{days} {plural}"
        lines[0] = (label, detail, charged)
    elif rest < 0:
        lines.append(("Price adjustment", None, rest))
    return [{"label": a, "detail": b, "amount": str(c)} for a, b, c in lines]


def _price(booking: Any, vehicle: Any, driver: Any, *, total: Decimal, discount: Decimal, currency: str,
           reasons: Iterable[Optional[str]] = ()) -> dict:
    return {
        "currency": currency,
        "lines": price_lines(booking, vehicle, driver, total + discount),
        "discount": str(discount),
        "discount_reason": "; ".join(dict.fromkeys(r.strip() for r in reasons if r and r.strip())) or None,
        "total": str(total),
        "deposit": str(_dec(getattr(booking, "deposit_amount", 0))),
    }


async def live_price(db: AsyncSession, booking: Any, vehicle: Any, driver: Any) -> dict:
    """The price as it is charged now (plain strings: it is stored as JSON)."""
    docs = (
        await db.execute(
            select(Invoice)
            .where(
                Invoice.booking_id == booking.id,
                Invoice.tenant_id == booking.tenant_id,
                Invoice.status != InvoiceStatus.void,
                Invoice.invoice_kind.in_(PRICE_KINDS),
            )
            .order_by(Invoice.id.desc())
        )
    ).scalars().all()
    used = [d for d in docs if d.doc_type == "invoice"] or [d for d in docs if d.doc_type == "quotation"][:1]
    currency = getattr(booking, "currency_code", None) or "KES"
    if not used:
        return _price(booking, vehicle, driver, total=_dec(booking.total_amount), discount=ZERO, currency=currency)
    # Same rule as the invoice itself: a discount counts when it has a percentage.
    discounted = [d for d in used if _dec(d.discount_amount) > 0 and Decimal(d.discount_percent or 0) > 0]
    return _price(
        booking, vehicle, driver,
        total=sum((_dec(d.amount_due) for d in used), ZERO),
        discount=sum((_dec(d.discount_amount) for d in discounted), ZERO),
        currency=used[0].currency_code or currency,
        reasons=[d.discount_reason for d in reversed(discounted)],
    )


# ------------------------------------------------- who, which car, which dates
def _plain(value: Any) -> Any:
    value = getattr(value, "value", value)          # enums
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    return value


def _facts(obj: Any, fields: tuple[str, ...]) -> Optional[dict]:
    return None if obj is None else {f: _plain(getattr(obj, f, None)) for f in fields}


def _when(value: Optional[datetime]) -> Optional[str]:
    return timeutils.to_platform_iso(value) if value else None


def build(booking: Any, client: Any, vehicle: Any, driver: Any, price: dict, company: Optional[dict] = None) -> dict:
    return {
        # Only on a trip a company pays for: the company is the hirer (app/companies/terms.py).
        **({"company": company} if company else {}),
        "booking": {
            **_facts(booking, BOOKING_FIELDS),
            # The exact times win: some edits only move those.
            "start_date": _when(getattr(booking, "pickup_at", None) or booking.start_date),
            "end_date": _when(getattr(booking, "scheduled_return_at", None) or booking.end_date),
            "billable_days": booking.billable_days,
            "daily_rate": str(booking.daily_rate) if booking.daily_rate is not None else None,
        },
        "client": _facts(client, CLIENT_FIELDS),
        "vehicle": _facts(vehicle, VEHICLE_FIELDS),
        "driver": _facts(driver, DRIVER_FIELDS),
        "price": price,
    }


async def _people(db: AsyncSession, booking: Booking) -> tuple[Any, Any, Any]:
    """Client, car and driver, read here so it doesn't matter what the caller loaded."""
    async def one(model, pk):
        if not pk:
            return None
        return (await db.execute(select(model).where(model.id == pk))).scalars().first()

    return (await one(Client, booking.client_id), await one(Vehicle, booking.vehicle_id),
            await one(Driver, booking.driver_id))


async def live_snapshot(db: AsyncSession, booking: Booking) -> dict:
    """The booking as a contract would show it now."""
    client, vehicle, driver = await _people(db, booking)
    return build(booking, client, vehicle, driver, await live_price(db, booking, vehicle, driver),
                 await company_hirer(db, booking, client.full_name if client else None))


async def snapshot_at_total(db: AsyncSession, booking: Booking, total: Any, currency: str) -> dict:
    """The same with a known total instead of today's invoices (older signed versions)."""
    client, vehicle, driver = await _people(db, booking)
    price = _price(booking, vehicle, driver, total=_dec(total), discount=ZERO, currency=currency)
    return build(booking, client, vehicle, driver, price,
                 await company_hirer(db, booking, client.full_name if client else None))


def signed_snapshot(contract: Any) -> Optional[dict]:
    """What the client signed, or None (not signed, or signed before this was kept)."""
    if not contract or not getattr(contract, "signed_by_client", False):
        return None
    return (getattr(contract, "signed_terms", None) or {}).get(SNAPSHOT)


async def shown(db: AsyncSession, contract: Any, booking: Booking) -> dict:
    """What this contract shows: as signed, otherwise the booking as it is now."""
    return signed_snapshot(contract) or await live_snapshot(db, booking)


def freeze(contract: Any, snapshot: dict) -> None:
    """Save what the contract shows with the signature (a new dict, so it is stored)."""
    contract.signed_terms = {**(contract.signed_terms or {}), SNAPSHOT: snapshot}


def same(a: dict, b: dict) -> bool:
    """Do these read the same to the client?"""
    def core(snap: dict) -> dict:
        return {
            part: {k: v for k, v in value.items() if k not in VOLATILE.get(part, ())}
            if isinstance(value, dict) else value
            for part, value in snap.items()
        }
    return core(a) == core(b)


def same_price(a: dict, b: dict) -> bool:
    """Total, discount and currency (the deposit is changed on its own)."""
    keys = ("currency", "total", "discount")
    return all(a["price"].get(k) == b["price"].get(k) for k in keys)


# ---------------------------------------------------------- for the PDF page
def _dates(values: Optional[dict], names: tuple[str, ...], parse) -> Optional[SimpleNamespace]:
    if values is None:
        return None
    out = dict(values)
    for name in names:
        out[name] = parse(out[name]) if out.get(name) else None
    return SimpleNamespace(**out)


def view(snapshot: dict) -> dict:
    """The snapshot as objects the contract template can read."""
    return {
        "booking": _dates(snapshot["booking"], ("start_date", "end_date"), datetime.fromisoformat),
        "client": _dates(snapshot["client"], ("dl_expiry",), date.fromisoformat),
        "vehicle": _dates(snapshot["vehicle"], ("insurance_expiry",), datetime.fromisoformat),
        "driver": _dates(snapshot["driver"], ("dl_expiry",), date.fromisoformat),
        "price": snapshot["price"],
        "hirer": snapshot.get("company"),
    }
