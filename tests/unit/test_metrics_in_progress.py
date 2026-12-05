"""``http_requests_in_progress`` gauge and its ``METRICS_IN_PROGRESS`` switch (#297)."""

from __future__ import annotations

import asyncio
import dataclasses
from typing import Any, Callable, Iterator, Optional
from unittest.mock import patch

import pytest
from asgiref.sync import iscoroutinefunction, markcoroutinefunction
from django.core.exceptions import ImproperlyConfigured, PermissionDenied
from django.core.handlers.exception import convert_exception_to_response
from django.http import HttpRequest, HttpResponse
from django.test import RequestFactory, override_settings
from prometheus_client import REGISTRY

from observe_kit.context import reset_request_context
from observe_kit.metrics import HTTP_REQUESTS_IN_PROGRESS, PrometheusRequestMiddleware
from observe_kit.settings import ObserveKitSettings, get_observe_kit_settings


def _value() -> float:
    value = REGISTRY.get_sample_value("http_requests_in_progress")
    assert value is not None
    return value


@pytest.fixture
def baseline() -> Iterator[float]:
    """The gauge is process-global: compare against its start value and require a return to it."""
    reset_request_context()
    start = _value()
    yield start
    reset_request_context()
    assert _value() == start


def _get(path: str = "/x/") -> HttpRequest:
    return RequestFactory().get(path)


# --- registration and setting -------------------------------------------------------------


def test_gauge_registered_without_labels() -> None:
    assert HTTP_REQUESTS_IN_PROGRESS._name == "http_requests_in_progress"
    assert HTTP_REQUESTS_IN_PROGRESS._labelnames == ()
    assert HTTP_REQUESTS_IN_PROGRESS._documentation == "HTTP requests currently being handled"


def test_gauge_uses_livesum_for_multiprocess() -> None:
    assert HTTP_REQUESTS_IN_PROGRESS._multiprocess_mode == "livesum"


@pytest.mark.parametrize(
    ("config", "env", "expected"),
    [
        ({}, None, True),
        ({"METRICS_IN_PROGRESS": False}, None, False),
        ({"METRICS_IN_PROGRESS": "off"}, None, False),
        ({}, "off", False),
        ({}, "on", True),
    ],
)
def test_setting_resolution(
    monkeypatch: pytest.MonkeyPatch, config: dict[str, Any], env: Optional[str], expected: bool
) -> None:
    monkeypatch.delenv("OBSERVE_KIT_METRICS_IN_PROGRESS", raising=False)
    if env is not None:
        monkeypatch.setenv("OBSERVE_KIT_METRICS_IN_PROGRESS", env)
    with override_settings(OBSERVE_KIT=config):
        assert get_observe_kit_settings().metrics_in_progress is expected


def test_garbage_value_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OBSERVE_KIT_METRICS_IN_PROGRESS", "garbage")
    with override_settings(OBSERVE_KIT={}):
        with pytest.raises(ImproperlyConfigured, match="METRICS_IN_PROGRESS"):
            get_observe_kit_settings()


def test_dataclass_default_is_on() -> None:
    field = next(
        f for f in dataclasses.fields(ObserveKitSettings) if f.name == "metrics_in_progress"
    )
    assert field.default is True


# --- middleware ----------------------------------------------------------------------------


def test_one_in_flight_then_back_to_baseline(baseline: float) -> None:
    seen: list[float] = []

    def view(request: HttpRequest) -> HttpResponse:
        seen.append(_value())
        return HttpResponse()

    PrometheusRequestMiddleware(view)(_get())
    assert seen == [baseline + 1]


def test_view_exception_returns_to_baseline(baseline: float) -> None:
    def view(request: HttpRequest) -> HttpResponse:
        raise RuntimeError("boom")

    response = PrometheusRequestMiddleware(convert_exception_to_response(view))(_get())
    assert response.status_code == 500


def test_permission_denied_view_returns_to_baseline(baseline: float) -> None:
    def view(request: HttpRequest) -> HttpResponse:
        raise PermissionDenied

    response = PrometheusRequestMiddleware(convert_exception_to_response(view))(_get())
    assert response.status_code == 403


def test_inner_short_circuit_returns_to_baseline(baseline: float) -> None:
    PrometheusRequestMiddleware(lambda r: HttpResponse(status=403))(_get())


def test_outer_short_circuit_never_touches_gauge(baseline: float) -> None:
    PrometheusRequestMiddleware(lambda r: HttpResponse())  # constructed, never called
    assert _value() == baseline


def test_base_exception_returns_to_baseline(baseline: float) -> None:
    def view(request: HttpRequest) -> HttpResponse:
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        PrometheusRequestMiddleware(view)(_get())


def test_decrement_exactly_once(baseline: float) -> None:
    middleware = PrometheusRequestMiddleware(lambda r: HttpResponse())
    request = _get()
    middleware(request)
    middleware._release(request)
    middleware._release(request)
    assert _value() == baseline


def test_concurrent_requests_do_not_interfere(baseline: float) -> None:
    seen: list[float] = []

    def view(request: HttpRequest) -> HttpResponse:
        seen.append(_value())
        if request.path == "/outer/":
            middleware(_get("/inner/"))
            seen.append(_value())
        return HttpResponse()

    middleware = PrometheusRequestMiddleware(view)
    middleware(_get("/outer/"))
    assert seen == [baseline + 1, baseline + 2, baseline + 1]


def test_setting_off_is_inert(baseline: float) -> None:
    seen: list[float] = []

    def view(request: HttpRequest) -> HttpResponse:
        seen.append(_value())
        return HttpResponse()

    with override_settings(OBSERVE_KIT={"METRICS_IN_PROGRESS": False}):
        PrometheusRequestMiddleware(view)(_get())
    assert seen == [baseline]


def test_tracking_failure_does_not_break_request(baseline: float) -> None:
    with patch.object(HTTP_REQUESTS_IN_PROGRESS, "inc", side_effect=RuntimeError):
        response = PrometheusRequestMiddleware(lambda r: HttpResponse())(_get())
    assert response.status_code == 200


def test_release_failure_does_not_break_request(baseline: float) -> None:
    middleware = PrometheusRequestMiddleware(lambda r: HttpResponse())
    with patch.object(HTTP_REQUESTS_IN_PROGRESS, "dec", side_effect=RuntimeError):
        assert middleware(_get()).status_code == 200
    HTTP_REQUESTS_IN_PROGRESS.dec()  # undo the inc whose dec we sabotaged


def _async_middleware(view: Callable[[HttpRequest], Any]) -> Any:
    markcoroutinefunction(view)
    middleware = PrometheusRequestMiddleware(view)
    assert iscoroutinefunction(middleware)
    return middleware


def test_async_normal_and_cancelled_return_to_baseline(baseline: float) -> None:
    async def ok(request: HttpRequest) -> HttpResponse:
        assert _value() == baseline + 1
        return HttpResponse()

    async def disconnect(request: HttpRequest) -> HttpResponse:
        raise asyncio.CancelledError

    assert asyncio.run(_async_middleware(ok)(_get())).status_code == 200
    assert _value() == baseline
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(_async_middleware(disconnect)(_get()))
    assert _value() == baseline


def test_setting_off_emits_no_series() -> None:
    from prometheus_client import generate_latest

    from observe_kit.metrics import prometheus as prom

    prom._reset_in_progress_for_tests()
    try:
        with override_settings(OBSERVE_KIT={"METRICS_IN_PROGRESS": False}):
            PrometheusRequestMiddleware(lambda r: HttpResponse())(_get())
        assert b"http_requests_in_progress" not in generate_latest()
    finally:
        prom._reset_in_progress_for_tests()
        prom.get_in_progress_gauge()
