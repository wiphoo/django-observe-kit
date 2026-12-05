"""Route label classification for unresolved requests (#295)."""

import random
import string
from unittest.mock import Mock, patch

import pytest
from django.http import HttpResponse
from django.test import RequestFactory, override_settings

from observe_kit.context import get_request_context, reset_request_context
from observe_kit.context_middleware import RequestContextMiddleware
from observe_kit.metrics.middleware import PrometheusRequestMiddleware
from observe_kit.route_labels import (
    ROUTE_LABELS,
    ROUTE_STATIC,
    ROUTE_UNKNOWN,
    ROUTE_UNMATCHED,
    RouteClassificationError,
    classify_unresolved_route,
    get_classify_unresolved_routes,
    static_path_prefix,
)


@pytest.fixture(autouse=True)
def _reset_context() -> None:
    reset_request_context()
    yield
    reset_request_context()


# --- setting ---------------------------------------------------------------


@override_settings(OBSERVE_KIT={})
def test_setting_defaults_true_empty_config() -> None:
    assert get_classify_unresolved_routes() is True


def test_setting_defaults_true_no_config() -> None:
    with override_settings():
        from django.conf import settings

        if hasattr(settings, "OBSERVE_KIT"):
            del settings.OBSERVE_KIT
        assert get_classify_unresolved_routes() is True


@pytest.mark.parametrize("raw", [True, "true", "1", "on"])
def test_setting_true_values(raw: object) -> None:
    with override_settings(OBSERVE_KIT={"CLASSIFY_UNRESOLVED_ROUTES": raw}):
        assert get_classify_unresolved_routes() is True


@pytest.mark.parametrize("raw", [False, "false", "0"])
def test_setting_false_values(raw: object) -> None:
    with override_settings(OBSERVE_KIT={"CLASSIFY_UNRESOLVED_ROUTES": raw}):
        assert get_classify_unresolved_routes() is False


@pytest.mark.parametrize("raw", ["", "   "])
def test_setting_empty_string_is_unset(raw: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """A templated-but-unset value must not silently disable the feature."""
    with override_settings(OBSERVE_KIT={"CLASSIFY_UNRESOLVED_ROUTES": raw}):
        assert get_classify_unresolved_routes() is True
    monkeypatch.setenv("OBSERVE_KIT_CLASSIFY_UNRESOLVED_ROUTES", raw)
    with override_settings(OBSERVE_KIT={}):
        assert get_classify_unresolved_routes() is True


def test_setting_env_var(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OBSERVE_KIT_CLASSIFY_UNRESOLVED_ROUTES", "false")
    with override_settings(OBSERVE_KIT={}):
        assert get_classify_unresolved_routes() is False


@pytest.mark.parametrize("raw", ["maybe", 2])
def test_setting_invalid_raises(raw: object) -> None:
    with override_settings(OBSERVE_KIT={"CLASSIFY_UNRESOLVED_ROUTES": raw}):
        with pytest.raises(RouteClassificationError, match="CLASSIFY_UNRESOLVED_ROUTES"):
            get_classify_unresolved_routes()


@override_settings(STATIC_URL="/static/")
def test_invalid_setting_does_not_break_other_components() -> None:
    """Bad value: other settings still load; the middleware warns and uses the default."""
    from observe_kit.settings import get_observe_kit_settings

    with override_settings(OBSERVE_KIT={"CLASSIFY_UNRESOLVED_ROUTES": "maybe"}):
        get_observe_kit_settings()
        _run(_middleware(), "/nope", 404)
    assert get_request_context().route == ROUTE_UNMATCHED


def test_check_reports_invalid_setting() -> None:
    from observe_kit.checks import check_route_classification

    with override_settings(OBSERVE_KIT={"CLASSIFY_UNRESOLVED_ROUTES": "maybe"}):
        msgs = check_route_classification(None)
    assert [m.id for m in msgs] == ["observe_kit.E005"]
    with override_settings(OBSERVE_KIT={}):
        assert check_route_classification(None) == []


# --- pure classifier -------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("/static/", "/static/"),
        ("/static", "/static/"),
        ("static/", "/static/"),
        ("/app/static/", "/app/static/"),
        ("https://cdn.example.com/assets/", "/assets/"),
        ("//cdn.example.com/s/", "/s/"),
        ("https://cdn.example.com/", None),
        ("https://cdn.example.com", None),
        ("", None),
        (None, None),
        (123, None),
        ("/", None),
        ("/my%20static/", "/my static/"),
    ],
)
def test_static_path_prefix(value: object, expected: object) -> None:
    assert static_path_prefix(value) == expected


@pytest.mark.parametrize(
    ("path", "status", "prefix", "expected"),
    [
        ("/static/a.css", 200, "/static/", ROUTE_STATIC),
        ("/static/a.css", 304, "/static/", ROUTE_STATIC),
        ("/static/missing.css", 404, "/static/", ROUTE_STATIC),
        ("/nope", 404, "/static/", ROUTE_UNMATCHED),
        (None, 404, "/static/", ROUTE_UNMATCHED),
        ("/old", 301, "/static/", ROUTE_UNKNOWN),
        ("/x", 400, "/static/", ROUTE_UNKNOWN),
        ("/x", None, "/static/", ROUTE_UNKNOWN),
        ("/staticfiles/a.css", 200, "/static/", ROUTE_UNKNOWN),
        ("/static", 200, "/static/", ROUTE_UNKNOWN),
        ("/static/a.css", 200, None, ROUTE_UNKNOWN),
    ],
)
def test_classify(path: object, status: object, prefix: object, expected: str) -> None:
    assert classify_unresolved_route(path, status, prefix) == expected  # type: ignore[arg-type]


def test_classifier_output_is_always_a_constant() -> None:
    rng = random.Random(295)
    for _ in range(300):
        path = "/" + "".join(rng.choices(string.printable, k=rng.randint(1, 60)))
        out = classify_unresolved_route(path, rng.choice([200, 301, 404, 500]), "/static/")
        assert out in ROUTE_LABELS


# --- wiring ----------------------------------------------------------------


def _middleware() -> RequestContextMiddleware:
    return RequestContextMiddleware(Mock(return_value=HttpResponse()))


def _run(mw: RequestContextMiddleware, path: str, status: int) -> object:
    request = RequestFactory().get(path)
    mw.process_request(request)
    mw.process_response(request, HttpResponse(status=status))
    return request


@override_settings(STATIC_URL="/static/")
@pytest.mark.parametrize("status", [200, 304])
def test_static_200_and_304_label_static(status: int) -> None:
    _run(_middleware(), "/static/app.css", status)
    assert get_request_context().route == ROUTE_STATIC


@override_settings(STATIC_URL="/my%20static/")
def test_percent_encoded_static_url_matches_decoded_path() -> None:
    _run(_middleware(), "/my static/a.css", 200)
    assert get_request_context().route == ROUTE_STATIC


@override_settings(STATIC_URL="/static/")
def test_404_under_static_url_is_static_not_unmatched() -> None:
    """Documented: a missing asset under STATIC_URL is `static` (decision in #295)."""
    _run(_middleware(), "/static/missing.css", 404)
    assert get_request_context().route == ROUTE_STATIC


@override_settings(STATIC_URL="/static/")
def test_resolver_404_labels_unmatched() -> None:
    _run(_middleware(), "/nope", 404)
    assert get_request_context().route == ROUTE_UNMATCHED


@override_settings(STATIC_URL="/static/")
def test_resolved_route_unchanged_on_404() -> None:
    mw = _middleware()
    request = RequestFactory().get("/api/items/9/")
    mw.process_request(request)
    request.resolver_match = Mock(route="api/items/<int:pk>/", view_name="items")
    mw.process_view(request, Mock(), (), {})
    mw.process_response(request, HttpResponse(status=404))
    assert get_request_context().route == "api/items/<int:pk>/"


def _metrics_route(request: object, status: int) -> str:
    with patch("observe_kit.metrics.middleware.observe_request") as observe:
        PrometheusRequestMiddleware(Mock()).process_response(request, HttpResponse(status=status))
    return str(observe.call_args.kwargs["route"])


@override_settings(STATIC_URL="/static/")
@pytest.mark.parametrize("status", [301, 400])
def test_other_unresolved_stay_unknown_in_metrics(status: int) -> None:
    request = _run(_middleware(), "/old", status)
    assert get_request_context().route == ROUTE_UNKNOWN
    assert _metrics_route(request, status) == "unknown"


@override_settings(STATIC_URL="/static/", OBSERVE_KIT={"CLASSIFY_UNRESOLVED_ROUTES": False})
@pytest.mark.parametrize(("path", "status"), [("/static/a.css", 200), ("/nope", 404)])
def test_explicit_off_restores_unknown(path: str, status: int) -> None:
    request = _run(_middleware(), path, status)
    assert get_request_context().route is None
    assert _metrics_route(request, status) == "unknown"


@override_settings(STATIC_URL="/static/", MEDIA_URL="/media/")
def test_media_url_not_static() -> None:
    _run(_middleware(), "/media/a.png", 200)
    assert get_request_context().route == ROUTE_UNKNOWN


@override_settings(STATIC_URL="/app/static/")
def test_prefixed_static_url() -> None:
    _run(_middleware(), "/app/static/a.css", 200)
    assert get_request_context().route == ROUTE_STATIC


@override_settings(STATIC_URL="https://cdn.example.com/assets/")
def test_cdn_static_url_uses_path_only() -> None:
    _run(_middleware(), "/assets/a.css", 200)
    assert get_request_context().route == ROUTE_STATIC


@override_settings(STATIC_URL="https://cdn.example.com/")
def test_host_only_cdn_url_disables_static() -> None:
    _run(_middleware(), "/anything", 200)
    assert get_request_context().route == ROUTE_UNKNOWN


@override_settings(STATIC_URL="/static/")
def test_three_signals_agree(caplog: pytest.LogCaptureFixture) -> None:
    """Metrics, request_complete log and span http.route all carry the same label."""
    from observe_kit.logging.middleware import RequestLoggingMiddleware
    from observe_kit.otel.middleware import TraceContextMiddleware

    request = RequestFactory().get("/nope")
    ctx_mw = _middleware()
    ctx_mw.process_request(request)
    span = Mock()
    span.get_span_context.return_value = Mock(trace_id=1, span_id=2)
    request._observe_kit_span = span
    response = HttpResponse(status=404)
    # Response phase order (bottom-up): RequestContext, Prometheus, Logging, Trace.
    ctx_mw.process_response(request, response)
    metrics_route = _metrics_route(request, 404)
    with caplog.at_level("INFO", logger="observe_kit.request"):
        RequestLoggingMiddleware(Mock()).process_response(request, response)
    log_route = get_request_context().as_log_context()["route"]
    TraceContextMiddleware.__new__(TraceContextMiddleware).process_response(request, response)

    assert metrics_route == ROUTE_UNMATCHED
    assert any(r.getMessage() == "request_complete" for r in caplog.records)
    assert log_route == ROUTE_UNMATCHED
    span.set_attribute.assert_any_call("http.route", ROUTE_UNMATCHED)
    span.update_name.assert_called_once_with("GET")


def _trace_response(request: object, response: object) -> Mock:
    from observe_kit.otel.middleware import TraceContextMiddleware

    span = Mock()
    span.get_span_context.return_value = Mock(trace_id=1, span_id=2)
    request._observe_kit_span = span  # type: ignore[attr-defined]
    TraceContextMiddleware.__new__(TraceContextMiddleware).process_response(request, response)
    return span


@override_settings(STATIC_URL="/static/")
def test_span_not_renamed_for_resolved_route() -> None:
    mw = _middleware()
    request = RequestFactory().get("/api/items/9/")
    mw.process_request(request)
    request.resolver_match = Mock(route="api/items/<int:pk>/", view_name="items")
    mw.process_view(request, Mock(), (), {})
    response = HttpResponse(status=200)
    mw.process_response(request, response)
    span = _trace_response(request, response)
    span.set_attribute.assert_any_call("http.route", "api/items/<int:pk>/")
    span.update_name.assert_not_called()


@override_settings(STATIC_URL="/static/", OBSERVE_KIT={"CLASSIFY_UNRESOLVED_ROUTES": False})
def test_span_not_renamed_when_classification_off() -> None:
    request = _run(_middleware(), "/nope", 404)
    span = _trace_response(request, HttpResponse(status=404))
    span.update_name.assert_not_called()


@override_settings(STATIC_URL="/static/")
def test_drf_style_route_keeps_span_name() -> None:
    """A route set by another integration (DRF) is not clobbered or renamed."""
    mw = _middleware()
    request = RequestFactory().get("/api/things/")
    mw.process_request(request)
    get_request_context().route = "api/things/"
    response = HttpResponse(status=200)
    mw.process_response(request, response)
    span = _trace_response(request, response)
    span.update_name.assert_not_called()


@override_settings(STATIC_URL="/static/")
def test_async_path_sets_flag_and_label() -> None:
    import asyncio

    from asgiref.sync import markcoroutinefunction

    async def view(request: object) -> HttpResponse:
        return HttpResponse(status=404)

    markcoroutinefunction(view)
    mw = RequestContextMiddleware(view)
    request = RequestFactory().get("/nope")
    response = asyncio.run(mw(request))
    assert response.status_code == 404
    # The route itself lives in a context var that the sync_to_async hop does not
    # propagate back here, so the request-bound flag is what we can observe.
    assert request._observe_kit_route_classified is True  # type: ignore[attr-defined]


@override_settings(STATIC_URL="/static/")
def test_label_never_derived_from_raw_path() -> None:
    paths = [
        "/.env",
        "/wp-admin",
        "/api/users/123",
        "/static/../../etc/passwd",
        "/" + "a" * 5000,
        "/static/\x00",
        "/ünï/コード",
        "/__overflow__",
    ] + [f"/scan/{i}" for i in range(200)]
    mw = _middleware()
    seen: set[str] = set()
    for path in paths:
        for status in (200, 404):
            request = _run(mw, path, status)
            route = _metrics_route(request, status)
            assert route in ROUTE_LABELS
            seen.add(route)
    assert len(seen) <= len(ROUTE_LABELS)
