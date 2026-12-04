"""Multi-process /metrics (#294): real worker subprocesses share a multiprocess dir."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from typing import Any, Optional
from unittest.mock import patch

import pytest
from django.core.exceptions import ImproperlyConfigured  # noqa: F401
from django.test import RequestFactory
from prometheus_client.parser import text_string_to_metric_families

from observe_kit.metrics import prometheus as prom
from observe_kit.metrics.prometheus import metrics_view


@pytest.fixture(autouse=True)
def _file_backed_storage(monkeypatch: pytest.MonkeyPatch) -> None:
    """The test process imported prometheus_client before the env var was set (in-memory
    storage); pretend it is file-backed so scrapes exercise the multiprocess registry."""
    from prometheus_client import values

    monkeypatch.setattr(values, "ValueClass", object())


_WORKER_SRC = """
import sys
from django.conf import settings
settings.configure()
from observe_kit.metrics.prometheus import observe_request
from prometheus_client import Gauge
g = Gauge("mp_test_in_progress", "t", multiprocess_mode="livesum")
print("ready", flush=True)
for line in sys.stdin:
    cmd = line.strip()
    if cmd == "inc":
        observe_request("GET", "mp-test", 200, 0.1, None, 1, 0.01)
    elif cmd == "gauge":
        g.set(1)
    print("ok", flush=True)
"""


class _Worker:
    def __init__(self, directory: Path) -> None:
        env = {**os.environ, "PROMETHEUS_MULTIPROC_DIR": str(directory)}
        self.proc = subprocess.Popen(
            [sys.executable, "-c", _WORKER_SRC],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
            env=env,
        )
        assert self.proc.stdout is not None
        assert self.proc.stdout.readline().strip() == "ready"

    def _send(self, cmd: str) -> None:
        assert self.proc.stdin is not None and self.proc.stdout is not None
        self.proc.stdin.write(cmd + "\n")
        self.proc.stdin.flush()
        assert self.proc.stdout.readline().strip() == "ok"

    def inc(self) -> None:
        self._send("inc")

    def gauge(self) -> None:
        self._send("gauge")

    def close(self) -> None:
        self.proc.terminate()
        self.proc.wait(timeout=10)
        if self.proc.stdin:
            self.proc.stdin.close()
        if self.proc.stdout:
            self.proc.stdout.close()


def _scrape() -> str:
    resp = metrics_view.as_view()(RequestFactory().get("/metrics"))
    assert resp.status_code == 200
    return bytes(resp.content).decode()


def _sample(text: str, name: str, **labels: str) -> Optional[float]:
    for family in text_string_to_metric_families(text):
        for s in family.samples:
            if s.name == name and all(s.labels.get(k) == v for k, v in labels.items()):
                return float(s.value)
    return None


def test_two_workers_counter_is_summed_and_monotonic(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PROMETHEUS_MULTIPROC_DIR", str(tmp_path))
    workers = [_Worker(tmp_path), _Worker(tmp_path)]
    try:
        for i in range(6):
            workers[i % 2].inc()
            value = _sample(_scrape(), "http_requests_total", route="mp-test")
            assert value == float(i + 1)
    finally:
        for w in workers:
            w.close()


def test_http_request_duration_count_is_summed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PROMETHEUS_MULTIPROC_DIR", str(tmp_path))
    workers = [_Worker(tmp_path), _Worker(tmp_path)]
    try:
        for w in workers:
            w.inc()
        text = _scrape()
        assert _sample(text, "http_request_duration_seconds_count", route="mp-test") == 2.0
    finally:
        for w in workers:
            w.close()


def test_disabled_mode_uses_default_registry(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PROMETHEUS_MULTIPROC_DIR", raising=False)
    monkeypatch.delenv("prometheus_multiproc_dir", raising=False)
    with patch.object(prom, "generate_latest", return_value=b"x") as spy:
        metrics_view.as_view()(RequestFactory().get("/metrics"))
    spy.assert_called_once_with()


def test_empty_env_var_is_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("prometheus_multiproc_dir", raising=False)
    monkeypatch.setenv("PROMETHEUS_MULTIPROC_DIR", "")
    assert prom.is_multiprocess() is False
    assert prom.multiprocess_dir() is None


def test_legacy_lowercase_env_var_is_honoured(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PROMETHEUS_MULTIPROC_DIR", raising=False)
    monkeypatch.setenv("prometheus_multiproc_dir", "/tmp/legacy")
    assert prom.multiprocess_dir() == "/tmp/legacy"


def test_auth_enforced_in_multiprocess_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, observe_kit_settings: Any
) -> None:
    monkeypatch.setenv("PROMETHEUS_MULTIPROC_DIR", str(tmp_path))
    with observe_kit_settings({"METRICS_AUTH": "token", "METRICS_TOKEN": "t"}):
        with patch.object(prom, "_build_registry") as spy:
            resp = metrics_view.as_view()(RequestFactory().get("/metrics"))
    assert resp.status_code == 401
    spy.assert_not_called()


def test_view_raises_improperly_configured_when_dir_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PROMETHEUS_MULTIPROC_DIR", str(tmp_path / "nope"))
    with pytest.raises(ImproperlyConfigured, match="PROMETHEUS_MULTIPROC_DIR"):
        metrics_view.as_view()(RequestFactory().get("/metrics"))


def test_check_warns_w002_for_missing_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from observe_kit.checks import check_multiprocess_dir

    monkeypatch.setenv("PROMETHEUS_MULTIPROC_DIR", str(tmp_path / "nope"))
    assert [m.id for m in check_multiprocess_dir(None)] == ["observe_kit.W002"]


def test_check_silent_when_dir_ok(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from observe_kit.checks import check_multiprocess_dir

    monkeypatch.setenv("PROMETHEUS_MULTIPROC_DIR", str(tmp_path))
    assert check_multiprocess_dir(None) == []


def test_check_silent_when_env_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    from observe_kit.checks import check_multiprocess_dir

    monkeypatch.delenv("PROMETHEUS_MULTIPROC_DIR", raising=False)
    monkeypatch.delenv("prometheus_multiproc_dir", raising=False)
    assert check_multiprocess_dir(None) == []


def test_livesum_gauge_sums_live_workers_and_drops_dead_worker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from prometheus_client import multiprocess

    monkeypatch.setenv("PROMETHEUS_MULTIPROC_DIR", str(tmp_path))
    a, b = _Worker(tmp_path), _Worker(tmp_path)
    try:
        a.gauge()
        b.gauge()
        assert _sample(_scrape(), "mp_test_in_progress") == 2.0
        a.close()
        multiprocess.mark_process_dead(a.proc.pid)
        assert _sample(_scrape(), "mp_test_in_progress") == 1.0
    finally:
        a.close()
        b.close()


def test_counters_survive_mark_process_dead(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from prometheus_client import multiprocess

    monkeypatch.setenv("PROMETHEUS_MULTIPROC_DIR", str(tmp_path))
    a, b = _Worker(tmp_path), _Worker(tmp_path)
    try:
        a.inc()
        a.inc()
        a.close()
        multiprocess.mark_process_dead(a.proc.pid)
        b.inc()
        assert _sample(_scrape(), "http_requests_total", route="mp-test") == 3.0
    finally:
        a.close()
        b.close()


def test_view_raises_when_env_set_after_prometheus_client_import(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from prometheus_client import values

    monkeypatch.setattr(values, "ValueClass", values.MutexValue)
    monkeypatch.setenv("PROMETHEUS_MULTIPROC_DIR", str(tmp_path))
    with pytest.raises(ImproperlyConfigured, match="before.*imported"):
        metrics_view.as_view()(RequestFactory().get("/metrics"))


def test_check_reports_e002_when_storage_is_in_memory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from prometheus_client import values

    from observe_kit.checks import check_multiprocess_dir

    monkeypatch.setattr(values, "ValueClass", values.MutexValue)
    monkeypatch.setenv("PROMETHEUS_MULTIPROC_DIR", str(tmp_path))
    msgs = check_multiprocess_dir(None)
    assert [m.id for m in msgs] == ["observe_kit.E002"]


def test_check_reports_e003_for_empty_env_var(monkeypatch: pytest.MonkeyPatch) -> None:
    from observe_kit.checks import check_multiprocess_dir

    monkeypatch.delenv("prometheus_multiproc_dir", raising=False)
    monkeypatch.setenv("PROMETHEUS_MULTIPROC_DIR", "")
    assert [m.id for m in check_multiprocess_dir(None)] == ["observe_kit.E003"]


def test_checks_are_registered_with_expected_levels(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from django.core.checks import ERROR, WARNING

    from observe_kit.checks import check_multiprocess_dir

    monkeypatch.setenv("PROMETHEUS_MULTIPROC_DIR", str(tmp_path / "nope"))
    assert [m.level for m in check_multiprocess_dir(None)] == [WARNING]
    monkeypatch.setenv("PROMETHEUS_MULTIPROC_DIR", "")
    assert [m.level for m in check_multiprocess_dir(None)] == [ERROR]


def test_check_no_e003_when_lowercase_empty_but_uppercase_set(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from observe_kit.checks import check_multiprocess_dir

    monkeypatch.setenv("PROMETHEUS_MULTIPROC_DIR", str(tmp_path))
    monkeypatch.setenv("prometheus_multiproc_dir", "")
    assert check_multiprocess_dir(None) == []
    assert prom.multiprocess_dir() == str(tmp_path)


def test_uppercase_empty_wins_over_lowercase_path(monkeypatch: pytest.MonkeyPatch) -> None:
    from observe_kit.checks import check_multiprocess_dir

    monkeypatch.setenv("PROMETHEUS_MULTIPROC_DIR", "")
    monkeypatch.setenv("prometheus_multiproc_dir", "/tmp/legacy")
    assert [m.id for m in check_multiprocess_dir(None)] == ["observe_kit.E003"]
    assert prom.multiprocess_dir() is None
