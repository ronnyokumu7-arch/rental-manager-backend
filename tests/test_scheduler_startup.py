"""After a restart the logs always say whether the automatic jobs are on, and how many."""
import asyncio

import pytest
from apscheduler.schedulers.asyncio import AsyncIOScheduler

from app.jobs import scheduler as jobs


@pytest.fixture
def fresh(monkeypatch):
    monkeypatch.setattr(jobs, "scheduler", AsyncIOScheduler(timezone="UTC"))


def _start():
    async def run():
        jobs.start_scheduler()
        running = jobs.scheduler.running
        if running:
            jobs.scheduler.shutdown(wait=False)
        return running
    return asyncio.run(run())


def test_switched_on_it_says_how_many_jobs_started(fresh, monkeypatch, capsys):
    monkeypatch.setenv("ENABLE_SCHEDULER", "true")
    assert _start() is True
    assert "Scheduler started with 10 job(s)." in capsys.readouterr().out


def test_switched_off_it_says_so_and_starts_nothing(fresh, monkeypatch, capsys):
    monkeypatch.delenv("ENABLE_SCHEDULER", raising=False)
    assert _start() is False
    assert "Scheduler is off" in capsys.readouterr().out
