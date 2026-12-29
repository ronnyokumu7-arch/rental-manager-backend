"""The agency's own public website (e.g. royride.com).

The website's server calls these endpoints with a secret website key. The key
belongs to one agency, so every answer comes from that agency's records only
(Postgres RLS is narrowed to its tenant_id). Customers see cars grouped by
make, model and seats, check which are free for their dates without giving any
details, and send a request that lands in the agency's Website enquiries list.
"""
