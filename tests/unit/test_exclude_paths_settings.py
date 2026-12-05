"""Settings parsing for EXCLUDE_PATHS (raw entries, never raises)."""

from typing import Any

import pytest

from observe_kit.settings import get_observe_kit_settings

FIELDS = (
    "exclude_paths",
    "exclude_paths_logging",
    "exclude_paths_tracing",
    "exclude_paths_metrics",
)


def test_defaults_are_empty(observe_kit_settings: Any) -> None:
    with observe_kit_settings({}):
        cfg = get_observe_kit_settings()
    assert [getattr(cfg, f) for f in FIELDS] == [(), (), (), ()]


def test_dict_list_and_bare_string(observe_kit_settings: Any) -> None:
    with observe_kit_settings({"EXCLUDE_PATHS": ["/a", "/b"], "EXCLUDE_PATHS_LOGGING": "/healthz"}):
        cfg = get_observe_kit_settings()
    assert cfg.exclude_paths == ("/a", "/b")
    assert cfg.exclude_paths_logging == ("/healthz",)


def test_env_comma_split_and_dict_wins(observe_kit_settings: Any, monkeypatch: Any) -> None:
    monkeypatch.setenv("OBSERVE_KIT_EXCLUDE_PATHS", "/a, /b")
    monkeypatch.setenv("OBSERVE_KIT_EXCLUDE_PATHS_LOGGING", "/l")
    monkeypatch.setenv("OBSERVE_KIT_EXCLUDE_PATHS_TRACING", "/t")
    monkeypatch.setenv("OBSERVE_KIT_EXCLUDE_PATHS_METRICS", "/m")
    with observe_kit_settings({}):
        cfg = get_observe_kit_settings()
    assert cfg.exclude_paths == ("/a", "/b")
    assert (cfg.exclude_paths_logging, cfg.exclude_paths_tracing) == (("/l",), ("/t",))
    assert cfg.exclude_paths_metrics == ("/m",)
    with observe_kit_settings({"EXCLUDE_PATHS": ["/z"]}):
        assert get_observe_kit_settings().exclude_paths == ("/z",)


@pytest.mark.parametrize(
    "raw, expected",
    [(123, (123,)), ([None], (None,)), (None, ()), ("", ()), ({"/b", "/a"}, ("/a", "/b"))],
)
def test_bad_values_kept_raw_and_do_not_raise(
    observe_kit_settings: Any, raw: Any, expected: Any
) -> None:
    with observe_kit_settings({"EXCLUDE_PATHS": raw}):
        assert get_observe_kit_settings().exclude_paths == expected


def test_comma_regex_survives_only_as_list_item(observe_kit_settings: Any) -> None:
    with observe_kit_settings({"EXCLUDE_PATHS": ["re:/a{1,3}"]}):
        assert get_observe_kit_settings().exclude_paths == ("re:/a{1,3}",)
    with observe_kit_settings({"EXCLUDE_PATHS": "re:/a{1,3}"}):  # bare string is comma-split
        assert get_observe_kit_settings().exclude_paths == ("re:/a{1", "3}")
