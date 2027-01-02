"""Everyone is free until FREE_UNTIL (user decision 2027-01-02): the daily
subscription job does nothing (no trial emails, nobody moved to past due or
suspended) and no trial or past-due warning is given. Agencies see no change."""
from datetime import timedelta
from types import SimpleNamespace

import pytest

from app.core import free_period
from app.core.free_period import FREE_UNTIL, billing_paused


def test_free_for_45_days_from_2_january_nairobi_time():
    assert FREE_UNTIL.isoformat() == "2027-02-15T21:00:00+00:00"  # 16 Feb 2027, 00:00 in Nairobi
    assert billing_paused(FREE_UNTIL - timedelta(seconds=1))
    assert not billing_paused(FREE_UNTIL)


@pytest.mark.asyncio
async def test_the_subscription_job_does_nothing_while_everyone_is_free(monkeypatch):
    from app.jobs import subscription_jobs

    monkeypatch.setattr(free_period, "billing_paused", lambda now=None: True)

    async def must_not_run(*_a, **_kw):
        raise AssertionError("the job went past the pause")

    monkeypatch.setattr(subscription_jobs, "get_redis", must_not_run)
    monkeypatch.setattr(subscription_jobs, "_handle_trial_ending_warnings", must_not_run)
    await subscription_jobs.run_subscription_lifecycle()


@pytest.mark.asyncio
async def test_the_job_runs_again_once_the_free_period_ends(monkeypatch):
    from app.core.config import get_settings
    from app.jobs import subscription_jobs

    monkeypatch.setattr(free_period, "billing_paused", lambda now=None: False)
    monkeypatch.setattr(get_settings(), "free_tenant_id", 1)
    reached = []

    async def no_redis():
        reached.append("redis")
        return None  # the job then stops safely by itself

    monkeypatch.setattr(subscription_jobs, "get_redis", no_redis)
    await subscription_jobs.run_subscription_lifecycle()
    assert reached == ["redis"]


@pytest.mark.asyncio
async def test_no_trial_or_past_due_warning_while_everyone_is_free(monkeypatch):
    from app.dependencies.subscription import get_subscription_warning
    from app.models.users import UserRole

    monkeypatch.setattr(free_period, "billing_paused", lambda now=None: True)
    user = SimpleNamespace(role=UserRole.tenant_admin, tenant_id=987654)
    assert await get_subscription_warning(current_user=user, db=None) is None
