"""DEBUG shows visitors full error pages: only a clear yes may turn it on."""
import pytest

from app.core.config import Settings


@pytest.mark.parametrize("value, on", [
    ("false", False), ("False", False), ("0", False), ("no", False), ("off", False),
    ("", False), (" ", False), ("release", False),
    ("true", True), ("True", True), (" true ", True), ("1", True),
])
def test_debug_is_on_only_for_a_clear_yes(monkeypatch, value, on):
    monkeypatch.setenv("DEBUG", value)
    assert Settings(_env_file=None).debug is on


@pytest.mark.parametrize("environment", ["production", "development"])
def test_debug_is_off_when_not_set(monkeypatch, environment):
    monkeypatch.delenv("DEBUG", raising=False)
    monkeypatch.setenv("ENVIRONMENT", environment)
    assert Settings(_env_file=None).debug is False
