"""How partner-facing facts read. Pure: no database, no I/O."""
from typing import Optional

from app.partners.end_reasons import VEHICLE_FAULT

# Written for the car owner, not the agency.
_END_NOTES = {
    "vehicle_change": "The client switched to another car.",
    "client_ended_early": "The client brought the car back early.",
    VEHICLE_FAULT: "Ended early because of a car fault. A last day under 12 hours isn't paid.",
    "other": "The agency ended this trip early.",
}

_STATE_BY_VEHICLE_STATUS = {
    "available": "available",
    "rented": "on_trip",
    "maintenance": "in_service",
    "pending_activation": "not_ready",
    "retired": "retired",
}


def end_note(end_reason: Optional[str]) -> Optional[str]:
    return _END_NOTES.get(end_reason) if end_reason else None


def car_state(vehicle_status: str, has_running_trip: bool) -> str:
    """A running trip wins; otherwise the fleet status, in the owner's words."""
    if has_running_trip:
        return "on_trip"
    return _STATE_BY_VEHICLE_STATUS.get(vehicle_status, "not_ready")


def last4(value: Optional[str]) -> Optional[str]:
    """The last four digits or characters of an account number, ignoring spaces."""
    if not value:
        return None
    compact = "".join(value.split())
    return compact[-4:] if compact else None


def car_name(make: Optional[str], model: Optional[str], year: Optional[int]) -> Optional[str]:
    parts = [str(year) if year else None, make, model]
    name = " ".join(p for p in parts if p)
    return name or None


SERVICE_SOON_KM = 1000
INSURANCE_SOON_DAYS = 30


def service_status(current_mileage: Optional[int], next_service_km: Optional[int]) -> str:
    """'due' at or past the service mark, 'soon' within 1,000 km, else 'ok'; 'unknown' with no mark."""
    if not next_service_km:
        return "unknown"
    left = next_service_km - (current_mileage or 0)
    if left <= 0:
        return "due"
    return "soon" if left <= SERVICE_SOON_KM else "ok"


def insurance_status(expiry, today) -> str:
    """'missing', 'expired', 'expiring' (within 30 days) or 'ok'. ``expiry`` may be a date or datetime."""
    if expiry is None:
        return "missing"
    day = expiry.date() if hasattr(expiry, "date") else expiry
    left = (day - today).days
    if left < 0:
        return "expired"
    return "expiring" if left <= INSURANCE_SOON_DAYS else "ok"


def clean_features(features) -> list[str]:
    """Trimmed, non-empty, de-duplicated (case-insensitive), at most 30 items of 60 characters."""
    seen, out = set(), []
    for item in features or []:
        text = " ".join(str(item).split())[:60]
        if text and text.lower() not in seen:
            seen.add(text.lower())
            out.append(text)
    return out[:30]
