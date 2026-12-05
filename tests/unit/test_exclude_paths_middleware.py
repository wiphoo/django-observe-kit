"""EXCLUDE_PATHS behaviour of the logging, tracing and metrics middleware, alone and chained."""

from typing import Any, Callable, Iterator, Tuple
from unittest.mock import Mock, patch

import pytest
from django.core.exceptions import ImproperlyConfigured
from django.http import HttpRequest, HttpResponse
from django.test import RequestFactory, override_settings

from observe_kit.context import reset_request_context
from observe_kit.context_middleware import RequestContextMiddleware
from observe_kit.logging.middleware import RequestLoggingMiddleware
from observe_kit.metrics.middleware import PrometheusRequestMiddleware
from observe_kit.otel.middleware import TraceContextMiddleware

rf = RequestFactory()


@pytest.fixture(autouse=True)
def _reset_context() -> Iterator[None]:
    reset_request_context()
    yield
    reset_request_context()


def _view(request: HttpRequest) -> HttpResponse:
    return HttpResponse(status=200)


def _run(path: str, **cfg: Any) -> Tuple[HttpRequest, Mock, Mock]:
    """Run the canonical chain for ``path``; return request, log mock, metrics mock."""
    with override_settings(OBSERVE_KIT=cfg):
        chain: Callable[[HttpRequest], HttpResponse] = _view
        for mw in (
            RequestContextMiddleware,
            PrometheusRequestMiddleware,
            RequestLoggingMiddleware,
            TraceContextMiddleware,
        ):
            chain = mw(chain)
        request = rf.get(path)
        with (
            patch("observe_kit.logging.middleware.logger") as log,
            patch("observe_kit.metrics.middleware.observe_request") as metrics,
        ):
            response = chain(request)
        request.response = response  # type: ignore[attr-defined]
    return request, log, metrics


def _logged(log: Mock) -> bool:
    return any(c.args and c.args[0] == "request_complete" for c in log.info.call_args_list)


def _traced(request: HttpRequest) -> bool:
    return hasattr(request, "_observe_kit_span")


def test_path_over_regex_limit_is_not_excluded_by_a_regex() -> None:
    _, log, metrics = _run("/" + "a" * 100, EXCLUDE_PATHS=["re:/a+"])
    assert not _logged(log) and metrics.call_count == 0
    _, log, metrics = _run("/" + "a" * 600, EXCLUDE_PATHS=["re:/a+"])
    assert _logged(log) and metrics.call_count == 1


# --- per-middleware -------------------------------------------------------------------------


@pytest.mark.parametrize("path", ["/healthz", "/metrics", "/api/items/"])
def test_default_emits_all_three_signals(path: str) -> None:
    request, log, metrics = _run(path)
    assert _logged(log) and _traced(request) and metrics.call_count == 1


def test_shared_list_silences_all_three_for_matching_path_only() -> None:
    request, log, metrics = _run("/healthz", EXCLUDE_PATHS=["/healthz"])
    assert not _logged(log) and not _traced(request) and metrics.call_count == 0
    request, log, metrics = _run("/api/", EXCLUDE_PATHS=["/healthz"])
    assert _logged(log) and _traced(request) and metrics.call_count == 1


def test_traced_exclusion_has_no_span_header_or_trace_ids() -> None:
    request, _, _ = _run("/health/live", EXCLUDE_PATHS=["re:/health(/.*)?"])
    assert not hasattr(request, "_observe_kit_trace_id")
    assert "X-Trace-Id" not in request.response  # type: ignore[attr-defined]


def test_excluded_path_ignores_inbound_traceparent() -> None:
    with override_settings(
        OBSERVE_KIT={"EXCLUDE_PATHS": ["/healthz"], "TRUST_INCOMING_TRACE_CONTEXT": True}
    ):
        mw = TraceContextMiddleware(Mock())
        request = rf.get(
            "/healthz", HTTP_TRACEPARENT="00-1234567890abcdef1234567890abcdef-1234567890abcdef-01"
        )
        mw.process_request(request)
        response = mw.process_response(request, HttpResponse())
    assert not _traced(request) and "X-Trace-Id" not in response


def test_excluded_path_exception_does_not_leak_span() -> None:
    with override_settings(OBSERVE_KIT={"EXCLUDE_PATHS": ["/healthz"]}):
        mw = TraceContextMiddleware(Mock())
        request = rf.get("/healthz")
        mw.process_request(request)
        mw.process_exception(request, ValueError("boom"))
        mw.process_response(request, HttpResponse(status=500))
    assert not _traced(request)


@pytest.mark.parametrize(
    "key, logged, traced, measured",
    [
        ("EXCLUDE_PATHS_LOGGING", False, True, True),
        ("EXCLUDE_PATHS_TRACING", True, False, True),
        ("EXCLUDE_PATHS_METRICS", True, True, False),
    ],
)
def test_per_signal_list_excludes_only_that_signal(
    key: str, logged: bool, traced: bool, measured: bool
) -> None:
    request, log, metrics = _run("/healthz", **{key: ["/healthz"]})
    assert (_logged(log), _traced(request), metrics.call_count == 1) == (logged, traced, measured)


def test_metrics_scrape_kept_while_logs_and_traces_dropped() -> None:
    request, log, metrics = _run(
        "/metrics", EXCLUDE_PATHS_LOGGING=["/metrics"], EXCLUDE_PATHS_TRACING=["/metrics"]
    )
    assert not _logged(log) and not _traced(request) and metrics.call_count == 1


def test_metrics_endpoint_not_excluded_implicitly() -> None:
    _, _, metrics = _run("/metrics", EXCLUDE_PATHS=["/healthz"])
    assert metrics.call_count == 1


def test_excluded_request_still_populates_request_context() -> None:
    request, _, _ = _run("/healthz", EXCLUDE_PATHS=["/healthz"])
    ctx = request._observe_kit_context  # type: ignore[attr-defined]
    assert ctx.status == 200 and ctx.path == "/healthz"
    assert hasattr(request, "_observe_kit_timer")


@pytest.mark.parametrize(
    "mw", [RequestLoggingMiddleware, TraceContextMiddleware, PrometheusRequestMiddleware]
)
def test_invalid_entry_raises_improperly_configured_on_init(mw: Any) -> None:
    with override_settings(OBSERVE_KIT={"EXCLUDE_PATHS": ["healthz"]}):
        with pytest.raises(ImproperlyConfigured, match="EXCLUDE_PATHS"):
            mw(Mock())


def test_excluded_path_adds_no_http_requests_total_series() -> None:
    from prometheus_client import REGISTRY

    from observe_kit.context import RequestContext, set_request_context

    labels = {"route": "/excluded-probe/", "tenant": "t-excl"}

    def count() -> Any:
        return REGISTRY.get_sample_value(
            "http_request_duration_seconds_count", {**labels, "method": "GET", "status": "200"}
        )

    with override_settings(OBSERVE_KIT={"EXCLUDE_PATHS": ["/excluded-probe/"]}):
        mw = PrometheusRequestMiddleware(Mock())
        ctx = RequestContext()
        ctx.method, ctx.route, ctx.tenant_id, ctx.status = "GET", "/excluded-probe/", "t-excl", 200
        set_request_context(ctx)
        before = count()
        mw.process_response(rf.get("/excluded-probe/"), HttpResponse())
        assert count() == before
        mw.process_response(rf.get("/other/"), HttpResponse())
        assert count() == (before or 0) + 1


# --- signal state of excluded requests (#297 gauge, #295 classification) ---------------------


def _gauge() -> float:
    from prometheus_client import REGISTRY

    value = REGISTRY.get_sample_value("http_requests_in_progress")
    assert value is not None
    return value


def _inflight_during(path: str, **cfg: Any) -> float:
    """Gauge value observed from inside the view while ``path`` is being handled."""
    seen: list[float] = []

    def view(request: HttpRequest) -> HttpResponse:
        seen.append(_gauge())
        return HttpResponse(status=200)

    with override_settings(OBSERVE_KIT=cfg):
        chain = PrometheusRequestMiddleware(view)
        before = _gauge()
        chain(rf.get(path))
        assert _gauge() == before  # always released
    return seen[0] - before


def test_excluded_path_does_not_move_in_progress_gauge() -> None:
    assert _inflight_during("/healthz", EXCLUDE_PATHS=["/healthz"]) == 0
    assert _inflight_during("/healthz", EXCLUDE_PATHS_METRICS=["/healthz"]) == 0


def test_non_excluded_path_still_increments_gauge() -> None:
    assert _inflight_during("/other", EXCLUDE_PATHS=["/healthz"]) == 1


def test_excluded_path_does_not_move_gauge_async() -> None:
    import asyncio

    from asgiref.sync import markcoroutinefunction
    from django.test import AsyncRequestFactory

    seen: list[float] = []

    async def view(request: HttpRequest) -> HttpResponse:
        seen.append(_gauge())
        return HttpResponse(status=200)

    markcoroutinefunction(view)

    async def go(path: str) -> float:
        before = _gauge()
        await PrometheusRequestMiddleware(view)(AsyncRequestFactory().get(path))  # type: ignore[misc]
        assert _gauge() == before
        return seen[-1] - before

    with override_settings(OBSERVE_KIT={"EXCLUDE_PATHS": ["/healthz"]}):
        assert asyncio.run(go("/healthz")) == 0
        assert asyncio.run(go("/other")) == 1


def _classified(path: str, **cfg: Any) -> Tuple[HttpRequest, Any]:
    from observe_kit.context import get_request_context

    def view(request: HttpRequest) -> HttpResponse:
        return HttpResponse(status=404)

    with override_settings(OBSERVE_KIT=cfg):
        request = rf.get(path)
        RequestContextMiddleware(view)(request)
        return request, get_request_context()


def test_excluded_path_gets_no_route_classification() -> None:
    request, ctx = _classified("/healthz", EXCLUDE_PATHS=["/healthz"])
    assert ctx.path == "/healthz"  # context still populated for downstream middleware
    assert ctx.status == 404
    assert ctx.route is None
    assert not hasattr(request, "_observe_kit_route_classified")


def test_non_excluded_unresolved_path_is_still_classified() -> None:
    request, ctx = _classified("/nope", EXCLUDE_PATHS=["/healthz"])
    assert ctx.route == "unmatched"
    assert request._observe_kit_route_classified is True  # type: ignore[attr-defined]


def test_classification_kept_when_only_some_signals_exclude_the_path() -> None:
    # Logs and metrics still consume the route label when only tracing skips the path.
    _, ctx = _classified("/healthz", EXCLUDE_PATHS_TRACING=["/healthz"])
    assert ctx.route == "unmatched"


_LONG = "/" + "a" * 600  # over MAX_REGEX_PATH_LENGTH
_REGEX = "re:/a+"


@pytest.mark.parametrize(
    ("cfg", "logged", "traced", "counted", "classified"),
    [
        # exact entry for one signal only: just that signal skips the long path
        (
            {"EXCLUDE_PATHS_LOGGING": [_LONG], "EXCLUDE_PATHS_TRACING": [_REGEX]},
            False,
            True,
            1,
            True,
        ),
        (
            {"EXCLUDE_PATHS_TRACING": [_LONG], "EXCLUDE_PATHS_METRICS": [_REGEX]},
            True,
            False,
            1,
            True,
        ),
        (
            {"EXCLUDE_PATHS_METRICS": [_LONG], "EXCLUDE_PATHS_LOGGING": [_REGEX]},
            True,
            True,
            0,
            True,
        ),
        # regex only, in every signal: the long path is observed everywhere
        ({"EXCLUDE_PATHS": [_REGEX]}, True, True, 1, True),
        # exact entry shared by all signals still excludes everything, no classification
        ({"EXCLUDE_PATHS": [_LONG, _REGEX]}, False, False, 0, False),
    ],
)
def test_long_path_mixed_exact_and_regex_config_is_decided_per_signal(
    cfg: Any, logged: bool, traced: bool, counted: int, classified: bool
) -> None:
    request, log, metrics = _run(_LONG, **cfg)
    assert (_logged(log), _traced(request), metrics.call_count) == (logged, traced, counted)
    _, ctx = _classified(_LONG, **cfg)
    assert (ctx.route is not None) is classified


def test_invalid_entries_do_not_break_request_context_middleware() -> None:
    _, ctx = _classified("/x", EXCLUDE_PATHS=["no-slash"])
    assert ctx.route == "unmatched"


def test_invalid_entries_are_logged_by_request_context_middleware(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level("WARNING", logger="observe_kit.context_middleware"):
        _classified("/x", EXCLUDE_PATHS=["no-slash"])
    assert any("EXCLUDE_PATHS" in r.getMessage() for r in caplog.records)


# --- async chain (ASGI) -----------------------------------------------------------------------


def _run_async(path: str, **cfg: Any) -> Tuple[HttpRequest, Mock]:
    import asyncio

    from asgiref.sync import markcoroutinefunction
    from django.test import AsyncRequestFactory

    async def view(request: HttpRequest) -> HttpResponse:
        return HttpResponse(status=200)

    markcoroutinefunction(view)

    async def go() -> HttpRequest:
        chain: Any = view
        for mw in (RequestLoggingMiddleware, TraceContextMiddleware):
            chain = mw(chain)
        request = AsyncRequestFactory().get(path)
        await chain(request)
        return request

    with override_settings(OBSERVE_KIT=cfg), patch("observe_kit.logging.middleware.logger") as log:
        request = asyncio.run(go())
    return request, log


def test_async_excluded_path_gets_no_log_and_no_span() -> None:
    request, log = _run_async("/healthz", EXCLUDE_PATHS=["/healthz"])
    assert not _logged(log) and not _traced(request)


def test_async_non_excluded_path_still_logged_and_traced() -> None:
    request, log = _run_async("/other", EXCLUDE_PATHS=["/healthz"])
    assert _logged(log) and _traced(request)


# --- child spans of excluded requests ---------------------------------------------------------


@pytest.fixture
def sdk() -> Iterator[Tuple[Any, Any]]:
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    with patch("observe_kit.otel.middleware.trace.get_tracer", provider.get_tracer):
        yield provider, exporter


def _run_with_child(provider: Any, path: str) -> None:
    """Run the tracing middleware around a view that opens a child span (e.g. a DB call)."""
    from opentelemetry import trace

    def view(request: HttpRequest) -> HttpResponse:
        with provider.get_tracer("db").start_as_current_span("SELECT 1"):
            pass
        return HttpResponse()

    with override_settings(OBSERVE_KIT={"EXCLUDE_PATHS": ["/healthz"]}):
        TraceContextMiddleware(view)(rf.get(path))
    assert not trace.get_current_span().get_span_context().is_valid  # nothing leaked


def test_child_spans_of_excluded_request_are_not_exported(sdk: Tuple[Any, Any]) -> None:
    provider, exporter = sdk
    _run_with_child(provider, "/healthz")
    assert [s.name for s in exporter.get_finished_spans()] == []


def test_child_spans_of_traced_request_are_parented(sdk: Tuple[Any, Any]) -> None:
    provider, exporter = sdk
    _run_with_child(provider, "/other")
    spans = {s.name: s for s in exporter.get_finished_spans()}
    assert set(spans) == {"GET /other", "SELECT 1"}
    assert spans["SELECT 1"].parent.span_id == spans["GET /other"].context.span_id


def test_excluded_request_exception_path_detaches_context(sdk: Tuple[Any, Any]) -> None:
    from opentelemetry import trace

    with override_settings(OBSERVE_KIT={"EXCLUDE_PATHS": ["/healthz"]}):
        mw = TraceContextMiddleware(Mock())
        request = rf.get("/healthz")
        mw.process_request(request)
        mw.process_exception(request, ValueError("boom"))
        mw.process_response(request, HttpResponse(status=500))
    assert not trace.get_current_span().get_span_context().is_valid


def test_excluded_request_resets_request_context() -> None:
    from observe_kit.context import get_request_context

    _run("/healthz", EXCLUDE_PATHS=["/healthz"])
    assert get_request_context().path in (None, "")


def test_child_spans_not_exported_with_package_default_sampler() -> None:
    """The provider configure_tracing() builds without OTEL_SAMPLE_RATE must honour it."""
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    from observe_kit.otel.config import init_tracing

    with (
        patch("observe_kit.otel.config.trace.set_tracer_provider") as mock_set,
        patch("observe_kit.otel.config._init_otel_log_export"),
        patch("observe_kit.otel.config._TRACING_INITIALIZED", False),
    ):
        init_tracing("svc-default-sampler", sample_rate=None)
    provider = mock_set.call_args[0][0]
    exporter = InMemorySpanExporter()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    with patch("observe_kit.otel.middleware.trace.get_tracer", provider.get_tracer):
        _run_with_child(provider, "/healthz")
        assert [s.name for s in exporter.get_finished_spans()] == []
        _run_with_child(provider, "/other")
        assert {s.name for s in exporter.get_finished_spans()} == {"GET /other", "SELECT 1"}


def test_async_excluded_request_detaches_in_a_different_context(
    sdk: Tuple[Any, Any], caplog: pytest.LogCaptureFixture
) -> None:
    """MiddlewareMixin runs process_request/process_response in separate sync_to_async calls."""
    import asyncio

    from asgiref.sync import markcoroutinefunction
    from django.test import AsyncRequestFactory
    from opentelemetry import trace

    async def view(request: HttpRequest) -> HttpResponse:
        return HttpResponse()

    markcoroutinefunction(view)

    async def go() -> bool:
        with override_settings(OBSERVE_KIT={"EXCLUDE_PATHS": ["/healthz"]}):
            await TraceContextMiddleware(view)(AsyncRequestFactory().get("/healthz"))
        return trace.get_current_span().get_span_context().is_valid

    with caplog.at_level("ERROR"):
        leaked = asyncio.run(go())
    assert not leaked
    assert not [r for r in caplog.records if "detach" in r.getMessage().lower()]
