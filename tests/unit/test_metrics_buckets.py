"""Histogram bucket settings, their system check and the lazily built histograms (#296)."""

from __future__ import annotations

from typing import Any

import pytest
from django.test import override_settings

from observe_kit.settings import (
    DEFAULT_DB_QUERIES_BUCKETS,
    DEFAULT_DB_TIME_BUCKETS,
    DEFAULT_DURATION_BUCKETS,
    MetricsBucketsError,
    get_observe_kit_settings,
)

SETTING_NAMES = [
    "METRICS_DURATION_BUCKETS",
    "METRICS_DB_TIME_BUCKETS",
    "METRICS_DB_QUERIES_BUCKETS",
]


# ---------------------------------------------------------------------------
# settings parsing
# ---------------------------------------------------------------------------


def test_defaults_when_unset() -> None:
    with override_settings(OBSERVE_KIT={}):
        cfg = get_observe_kit_settings()
    assert cfg.metrics_duration_buckets == (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10)
    assert cfg.metrics_duration_buckets == DEFAULT_DURATION_BUCKETS
    assert cfg.metrics_duration_buckets[0] <= 0.05
    assert cfg.metrics_db_time_buckets == (0.01, 0.05, 0.1, 0.25, 0.5, 1, 2, 5)
    assert cfg.metrics_db_time_buckets == DEFAULT_DB_TIME_BUCKETS
    assert cfg.metrics_db_queries_buckets == (1, 5, 10, 25, 50, 100, 250)
    assert cfg.metrics_db_queries_buckets == DEFAULT_DB_QUERIES_BUCKETS


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ([0.1, 1], (0.1, 1.0)),
        ((1, 2), (1.0, 2.0)),
        (["0.1", "0.5"], (0.1, 0.5)),
        ("0.005,0.01,0.05", (0.005, 0.01, 0.05)),
    ],
)
def test_valid_list_tuple_and_string(raw: Any, expected: tuple[float, ...]) -> None:
    with override_settings(OBSERVE_KIT={"METRICS_DURATION_BUCKETS": raw}):
        assert get_observe_kit_settings().metrics_duration_buckets == expected


def test_env_string_parsing_and_dict_precedence(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OBSERVE_KIT_METRICS_DURATION_BUCKETS", " 0.01, 0.5 ,2")
    monkeypatch.setenv("OBSERVE_KIT_METRICS_DB_TIME_BUCKETS", "0.2,0.4")
    monkeypatch.setenv("OBSERVE_KIT_METRICS_DB_QUERIES_BUCKETS", "3,9")
    with override_settings(OBSERVE_KIT={}):
        cfg = get_observe_kit_settings()
    assert cfg.metrics_duration_buckets == (0.01, 0.5, 2.0)
    assert cfg.metrics_db_time_buckets == (0.2, 0.4)
    assert cfg.metrics_db_queries_buckets == (3.0, 9.0)
    with override_settings(OBSERVE_KIT={"METRICS_DURATION_BUCKETS": [7]}):
        assert get_observe_kit_settings().metrics_duration_buckets == (7.0,)


INVALID = [
    [],
    "",
    "   ",
    "a,b",
    [0.1, "x"],
    [-1, 1],
    [0, 1],
    [2, 1],
    [1, 1],
    [True],
    [float("nan")],
    [float("inf")],
    "1,,2",
    5,
]


@pytest.mark.parametrize("name", SETTING_NAMES)
@pytest.mark.parametrize("bad", INVALID, ids=repr)
def test_invalid_rejected(name: str, bad: Any) -> None:
    with override_settings(OBSERVE_KIT={name: bad}):
        with pytest.raises(MetricsBucketsError, match=name):
            get_observe_kit_settings()


# ---------------------------------------------------------------------------
# system check (E004: E002/E003/W002 belong to the multiprocess checks)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("name", SETTING_NAMES)
def test_check_reports_invalid_buckets(name: str) -> None:
    from observe_kit.checks import check_metrics_buckets

    with override_settings(OBSERVE_KIT={name: [2, 1]}):
        msgs = check_metrics_buckets(None)
    assert [m.id for m in msgs] == ["observe_kit.E004"]
    assert name in msgs[0].msg


def test_check_silent_on_valid_and_default() -> None:
    from observe_kit.checks import check_metrics_buckets

    with override_settings(OBSERVE_KIT={}):
        assert check_metrics_buckets(None) == []
    with override_settings(OBSERVE_KIT={"METRICS_DURATION_BUCKETS": "0.1,1"}):
        assert check_metrics_buckets(None) == []


def test_auth_check_does_not_claim_bucket_errors() -> None:
    from observe_kit.checks import check_metrics_auth

    with override_settings(OBSERVE_KIT={"METRICS_DURATION_BUCKETS": []}):
        assert check_metrics_auth(None) == []


def test_auth_error_not_reported_as_bucket_error() -> None:
    from observe_kit.checks import check_metrics_buckets

    with override_settings(OBSERVE_KIT={"METRICS_AUTH": "bearer"}):
        assert check_metrics_buckets(None) == []


def test_run_checks_includes_e004() -> None:
    from django.core.checks import run_checks

    with override_settings(OBSERVE_KIT={"METRICS_DB_TIME_BUCKETS": "x"}):
        assert "observe_kit.E004" in {m.id for m in run_checks()}


def test_ready_does_not_raise_on_invalid_buckets(caplog: pytest.LogCaptureFixture) -> None:
    from django.apps import apps

    with override_settings(OBSERVE_KIT={"METRICS_DURATION_BUCKETS": [0]}):
        with caplog.at_level("ERROR", logger="observe_kit.apps"):
            apps.get_app_config("observe_kit").ready()
    assert "METRICS_DURATION_BUCKETS" in caplog.text
