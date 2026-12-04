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


def test_ready_still_raises_on_invalid_metrics_auth() -> None:
    from django.apps import apps
    from django.core.exceptions import ImproperlyConfigured

    with override_settings(OBSERVE_KIT={"METRICS_AUTH": "bearer"}):
        with pytest.raises(ImproperlyConfigured, match="METRICS_AUTH"):
            apps.get_app_config("observe_kit").ready()


# ---------------------------------------------------------------------------
# lazily built histograms
# ---------------------------------------------------------------------------


@pytest.fixture
def fresh_histograms() -> Any:
    from observe_kit.metrics import prometheus as prom

    prom._reset_histograms_for_tests()
    yield prom
    prom._reset_histograms_for_tests()


def _scrape() -> str:
    from django.test import RequestFactory

    from observe_kit.metrics.prometheus import metrics_view

    with override_settings(DEBUG=True):  # no unauthenticated-/metrics warning
        response = metrics_view.as_view()(RequestFactory().get("/metrics"))
    return bytes(response.content).decode()


def _observe(prom: Any) -> None:
    prom.observe_request("GET", "/x", 200, 0.03, "t", 3, 0.02)


def _le_values(output: str, metric: str) -> set[str]:
    prefix = f"{metric}_bucket"
    return {
        line.split('le="')[1].split('"')[0]
        for line in output.splitlines()
        if line.startswith(prefix) and 'le="' in line
    }


def test_default_http_buckets_in_metrics_output(fresh_histograms: Any) -> None:
    with override_settings(OBSERVE_KIT={}):
        _observe(fresh_histograms)
        output = _scrape()
    assert _le_values(output, "http_request_duration_seconds") == {
        "0.005",
        "0.01",
        "0.025",
        "0.05",
        "0.1",
        "0.25",
        "0.5",
        "1.0",
        "2.5",
        "5.0",
        "10.0",
        "+Inf",
    }


def test_overridden_buckets_in_metrics_output(fresh_histograms: Any) -> None:
    conf = {
        "METRICS_DURATION_BUCKETS": [0.02, 0.2],
        "METRICS_DB_TIME_BUCKETS": "0.03,0.3",
        "METRICS_DB_QUERIES_BUCKETS": [2, 20],
    }
    with override_settings(OBSERVE_KIT=conf):
        _observe(fresh_histograms)
        output = _scrape()
    assert _le_values(output, "http_request_duration_seconds") == {"0.02", "0.2", "+Inf"}
    assert _le_values(output, "db_time_per_request_seconds") == {"0.03", "0.3", "+Inf"}
    assert _le_values(output, "db_queries_per_request") == {"2.0", "20.0", "+Inf"}


def test_metrics_view_builds_histograms_before_any_request(fresh_histograms: Any) -> None:
    with override_settings(OBSERVE_KIT={}):
        output = _scrape()
    assert "# TYPE http_request_duration_seconds histogram" in output


def test_histograms_built_once_across_threads(fresh_histograms: Any) -> None:
    from concurrent.futures import ThreadPoolExecutor

    with override_settings(OBSERVE_KIT={}):
        with ThreadPoolExecutor(8) as pool:
            results = list(pool.map(lambda _: fresh_histograms._get_histograms(), range(8)))
    assert all(r is results[0] for r in results)


def test_import_does_not_build_histograms() -> None:
    import os
    import subprocess
    import sys

    code = (
        "import observe_kit.metrics.prometheus as p\n"
        "from prometheus_client import REGISTRY\n"
        "assert 'http_request_duration_seconds' not in REGISTRY._names_to_collectors\n"
    )
    env = {k: v for k, v in os.environ.items() if k != "DJANGO_SETTINGS_MODULE"}
    result = subprocess.run([sys.executable, "-I", "-c", code], env=env, capture_output=True)
    assert result.returncode == 0, result.stderr.decode()


def test_public_names_still_importable(fresh_histograms: Any) -> None:
    import observe_kit.metrics as metrics

    with override_settings(OBSERVE_KIT={}):
        hist = fresh_histograms._get_histograms()
        assert metrics.HTTP_REQUEST_DURATION is hist.http_duration
        assert metrics.DB_QUERIES_PER_REQUEST is hist.db_queries
        assert fresh_histograms.DB_TIME_PER_REQUEST is hist.db_time
    with pytest.raises(AttributeError):
        metrics.NOPE  # noqa: B018
