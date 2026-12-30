"""The app really serves the public check page's routes (2026-12-30).

The routes live in app/routers/contract/check.py, but the app mounts contract
routes through app/routers/contracts.py: a router left out there is never served,
even though calling its functions directly (as the other tests do) works.
"""


def test_the_app_serves_the_check_routes():
    from app.main import app

    # The app's published route list (app.routes holds included routers lazily).
    served = {(m.upper(), path) for path, ops in app.openapi()["paths"].items() for m in ops}
    for method, path in (
        ("GET", "/api/v1/contracts/public/check/{token}"),
        ("POST", "/api/v1/contracts/public/check/{token}/verify"),
        ("POST", "/api/v1/contracts/public/check/{token}/original"),
        ("GET", "/api/v1/contracts/{contract_id}/versions/{version}/original"),
        # One check page for agreements and receipts, and the agency's receipts (2026-12-30).
        ("GET", "/api/v1/check/{token}"),
        ("POST", "/api/v1/check/{token}/verify"),
        ("POST", "/api/v1/check/{token}/original"),
        ("GET", "/api/v1/invoices/{invoice_id}/receipts"),
        ("GET", "/api/v1/invoices/{invoice_id}/receipts/{receipt_id}/original"),
    ):
        assert (method, path) in served, f"{method} {path} is not served"
