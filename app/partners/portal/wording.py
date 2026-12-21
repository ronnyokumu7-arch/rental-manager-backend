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
