"""Why a trip ended early, as the partner module sees it. Pure: no app imports.

The values mirror ``app.models.bookings.EarlyEndReason`` (a test keeps them in
step). Only ``vehicle_fault`` changes how a partner earns; see
``app.partners.earnings``.
"""
from typing import Optional

VEHICLE_FAULT = "vehicle_fault"

END_REASON_LABELS = {
    "vehicle_change": "Client changed car",
    "client_ended_early": "Client ended the trip early",
    "vehicle_fault": "Car fault",
    "other": "Other",
}


def is_fault_end(reason: Optional[str]) -> bool:
    return reason == VEHICLE_FAULT
