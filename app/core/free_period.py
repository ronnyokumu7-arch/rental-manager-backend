"""Everyone uses Rental Garage free until FREE_UNTIL (user decision 2027-01-02:
"keep everyone on free for the next 45 days as we build the features. No agency
should know about this yet. They should just be able to use the system as is").

Until then the daily subscription job does nothing: no trial-ending emails, no
trial conversions, nobody moved to past due or suspended. Agencies see no change:
nothing announces the free period. A super-admin can still suspend an agency by hand
(routers/subscriptions.py), and that still blocks it.

What happens after FREE_UNTIL (plans, payment, trial ends) is still to be decided;
move this date if that isn't ready.
"""
from __future__ import annotations

from datetime import datetime, timezone

# 2027-01-02 + 45 days, midnight Nairobi time (21:00 UTC the day before).
FREE_UNTIL = datetime(2027, 2, 15, 21, 0, tzinfo=timezone.utc)


def billing_paused(now: datetime | None = None) -> bool:
    """True while everyone is free: the subscription job and its warnings stay off."""
    return (now or datetime.now(timezone.utc)) < FREE_UNTIL
