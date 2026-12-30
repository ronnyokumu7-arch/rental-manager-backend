"""Shared by every test in this folder."""
import pytest


@pytest.fixture(autouse=True)
def no_rate_limit():
    """The rate limiter is off in tests.

    Its counts live as long as the test run and most tests call from the same
    made-up address, so one test's calls could block another's ("slow down").
    A test about the limits themselves can set limiter.enabled = True.
    """
    from app.core.limiter import limiter

    was = limiter.enabled
    limiter.enabled = False
    yield
    limiter.enabled = was
