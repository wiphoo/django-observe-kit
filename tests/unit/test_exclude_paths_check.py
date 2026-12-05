"""System check ``observe_kit.E006`` for invalid EXCLUDE_PATHS entries."""

from typing import Any

import pytest
from django.core.checks import run_checks
from django.test import override_settings

from observe_kit.checks import check_exclude_paths

KEYS = ("EXCLUDE_PATHS", "EXCLUDE_PATHS_LOGGING", "EXCLUDE_PATHS_TRACING", "EXCLUDE_PATHS_METRICS")


@pytest.mark.parametrize("key", KEYS)
@pytest.mark.parametrize("bad", [[None], [123], ["healthz"], ["re:("]])
def test_invalid_entry_reported(key: str, bad: list[Any]) -> None:
    with override_settings(OBSERVE_KIT={key: bad}):
        msgs = check_exclude_paths(None)
    assert [m.id for m in msgs] == ["observe_kit.E006"]
    assert key in msgs[0].msg


def test_valid_and_default_are_silent() -> None:
    with override_settings(OBSERVE_KIT={"EXCLUDE_PATHS": ["/healthz", "re:/api/v[0-9]+/ping"]}):
        assert check_exclude_paths(None) == []
    with override_settings(OBSERVE_KIT={}):
        assert check_exclude_paths(None) == []


def test_one_error_per_invalid_entry() -> None:
    with override_settings(OBSERVE_KIT={"EXCLUDE_PATHS": ["a", "b", "/ok"]}):
        assert len(check_exclude_paths(None)) == 2


def test_silent_when_other_settings_invalid() -> None:
    # METRICS_AUTH is reported by E001; this check must not raise.
    with override_settings(OBSERVE_KIT={"METRICS_AUTH": "bogus", "EXCLUDE_PATHS": ["x"]}):
        assert check_exclude_paths(None) == []


def test_system_check_is_registered() -> None:
    with override_settings(OBSERVE_KIT={"EXCLUDE_PATHS": ["nope"]}):
        assert "observe_kit.E006" in {m.id for m in run_checks()}
