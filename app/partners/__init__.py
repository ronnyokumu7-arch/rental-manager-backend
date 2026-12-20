"""Partner module: partner accounts, their cars, trips, earnings and payouts.

Partners (vehicle owners) are suppliers, not agency staff. The module owns its
data and endpoints; core code talks to it only through
``app.partners.trips.sync_trip``.
"""
