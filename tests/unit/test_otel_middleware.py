"""Unit tests for OpenTelemetry middleware."""

from collections.abc import Iterator
from unittest.mock import MagicMock, Mock, patch

import pytest
from django.http import HttpResponse
from django.test import RequestFactory, override_settings
from opentelemetry.trace import Status, StatusCode

from observe_kit.context import reset_request_context
from observe_kit.otel.middleware import TraceContextMiddleware


@pytest.fixture
def request_factory() -> RequestFactory:
    """Django request factory."""
    return RequestFactory()


@pytest.fixture
def mock_get_response() -> Mock:
    """Mock get_response callable."""
    return Mock(return_value=HttpResponse(status=200))


@pytest.fixture
def reset_context() -> None:
    """Reset context before and after test."""
    reset_request_context()
    yield
    reset_request_context()


def test_trace_context_middleware_init(mock_get_response: Mock) -> None:
    """Test TraceContextMiddleware initialization."""
    middleware = TraceContextMiddleware(mock_get_response)
    assert middleware.get_response == mock_get_response
    # The middleware uses SpanNamer for naming spans
    assert middleware.namer is not None


@pytest.mark.usefixtures("recording_tracer")
def test_process_request_creates_span(
    request_factory: RequestFactory, mock_get_response: Mock, reset_context: None
) -> None:
    """Test that process_request creates a span."""
    from observe_kit.context import get_request_context

    middleware = TraceContextMiddleware(mock_get_response)
    request = request_factory.get("/test/")

    middleware.process_request(request)

    assert hasattr(request, "_observe_kit_span")
    assert hasattr(request, "_observe_kit_span_context_manager")
    context = get_request_context()
    assert context.trace_id is not None
    assert context.span_id is not None


@override_settings(OBSERVE_KIT={"TRUST_INCOMING_TRACE_CONTEXT": True})
def test_process_request_extracts_trace_context(
    request_factory: RequestFactory, mock_get_response: Mock, reset_context: None
) -> None:
    """Test that process_request extracts trace context from headers when trust is enabled."""
    middleware = TraceContextMiddleware(mock_get_response)
    request = request_factory.get(
        "/test/", HTTP_TRACEPARENT="00-1234567890abcdef1234567890abcdef-1234567890abcdef-01"
    )

    with patch("observe_kit.otel.middleware.extract") as mock_extract:
        # Return a valid mock context
        mock_context = Mock()
        mock_extract.return_value = mock_context

        middleware.process_request(request)

        mock_extract.assert_called_once()
        call_args = mock_extract.call_args[0][0]
        assert "traceparent" in call_args


@override_settings(OBSERVE_KIT={"TRUST_INCOMING_TRACE_CONTEXT": True})
def test_process_request_handles_exception(
    request_factory: RequestFactory, mock_get_response: Mock, reset_context: None
) -> None:
    """Test that process_request handles exceptions gracefully."""
    from observe_kit.context import get_request_context

    middleware = TraceContextMiddleware(mock_get_response)
    request = request_factory.get("/test/")

    with patch("observe_kit.otel.middleware.extract", side_effect=Exception("Test")):
        with patch("observe_kit.otel.middleware.logger") as mock_logger:
            middleware.process_request(request)

            mock_logger.warning.assert_called_once()
            context = get_request_context()
            assert context is not None


def test_process_request_exits_span_context_manager_on_setup_error(
    request_factory: RequestFactory, mock_get_response: Mock, reset_context: None
) -> None:
    """Errors after span entry should unwind the current span context."""
    middleware = TraceContextMiddleware(mock_get_response)
    request = request_factory.get("/test/")

    mock_span = Mock()
    mock_span_context = Mock()
    mock_span_context.is_valid = True
    mock_span_context.trace_id = 0x1234567890ABCDEF1234567890ABCDEF
    mock_span_context.span_id = 0x1234567890ABCDEF
    mock_span.get_span_context.return_value = mock_span_context

    mock_context_manager = Mock()
    mock_context_manager.__enter__ = Mock(return_value=mock_span)
    mock_context_manager.__exit__ = Mock(return_value=None)

    mock_tracer = Mock()
    mock_tracer.start_as_current_span.return_value = mock_context_manager

    with patch("observe_kit.otel.middleware.trace.get_tracer", return_value=mock_tracer):
        with patch.object(request, "get_host", side_effect=RuntimeError("boom")):
            with patch("observe_kit.otel.middleware.logger") as mock_logger:
                middleware.process_request(request)

    mock_context_manager.__exit__.assert_called_once()
    mock_logger.warning.assert_called_once()
    assert not hasattr(request, "_observe_kit_span")


def test_process_response_sets_status_code(
    request_factory: RequestFactory, mock_get_response: Mock, reset_context: None
) -> None:
    """Test that process_response sets status code on span."""
    middleware = TraceContextMiddleware(mock_get_response)
    request = request_factory.get("/test/")
    response = HttpResponse(status=200)
    mock_span = Mock()
    mock_span_context = Mock()
    mock_span_context.trace_id = 0x1234567890ABCDEF1234567890ABCDEF
    mock_span.get_span_context.return_value = mock_span_context
    request._observe_kit_span = mock_span
    request._observe_kit_span_context_manager = MagicMock()

    middleware.process_response(request, response)

    # Check that set_attribute was called with http.response.status_code (OTel semantic convention)
    calls = [
        call
        for call in mock_span.set_attribute.call_args_list
        if call[0][0] == "http.response.status_code"
    ]
    assert len(calls) > 0
    assert calls[0][0][1] == 200


def test_process_response_sets_ok_status_for_2xx_without_prior_error(
    request_factory: RequestFactory, mock_get_response: Mock, reset_context: None
) -> None:
    """Test that successful responses mark spans OK when no error was recorded."""
    middleware = TraceContextMiddleware(mock_get_response)
    request = request_factory.get("/test/")
    response = HttpResponse(status=204)
    mock_span = Mock()
    mock_span.status = Status(StatusCode.UNSET)
    mock_span_context = Mock()
    mock_span_context.trace_id = 0x1234567890ABCDEF1234567890ABCDEF
    mock_span.get_span_context.return_value = mock_span_context
    request._observe_kit_span = mock_span
    request._observe_kit_span_context_manager = MagicMock()

    middleware.process_response(request, response)

    assert any(
        call[0][0].status_code == StatusCode.OK for call in mock_span.set_status.call_args_list
    )


def test_process_response_preserves_prior_error_status_for_2xx(
    request_factory: RequestFactory, mock_get_response: Mock, reset_context: None
) -> None:
    """Test that a handled error is not overwritten by a later 2xx response."""
    middleware = TraceContextMiddleware(mock_get_response)
    request = request_factory.get("/test/")
    response = HttpResponse(status=200)
    mock_span = Mock()
    mock_span.status = Status(StatusCode.ERROR, "boom")
    mock_span_context = Mock()
    mock_span_context.trace_id = 0x1234567890ABCDEF1234567890ABCDEF
    mock_span.get_span_context.return_value = mock_span_context
    request._observe_kit_span = mock_span
    request._observe_kit_span_context_manager = MagicMock()

    middleware.process_response(request, response)

    assert not any(
        call[0][0].status_code == StatusCode.OK for call in mock_span.set_status.call_args_list
    )


def test_process_response_sets_error_status_for_5xx(
    request_factory: RequestFactory, mock_get_response: Mock, reset_context: None
) -> None:
    """Test that process_response sets error status for 5xx responses."""
    middleware = TraceContextMiddleware(mock_get_response)
    request = request_factory.get("/test/")
    response = HttpResponse(status=500)
    mock_span = Mock()
    mock_span_context = Mock()
    mock_span_context.trace_id = 0x1234567890ABCDEF1234567890ABCDEF
    mock_span.get_span_context.return_value = mock_span_context
    request._observe_kit_span = mock_span
    request._observe_kit_span_context_manager = MagicMock()

    middleware.process_response(request, response)

    mock_span.set_status.assert_called_once()
    call_args = mock_span.set_status.call_args[0][0]
    assert call_args.status_code == StatusCode.ERROR


def test_process_response_does_not_set_error_for_4xx(
    request_factory: RequestFactory, mock_get_response: Mock, reset_context: None
) -> None:
    """Test that process_response does NOT set error status for 4xx responses.

    Per OTel semantic conventions, only 5xx server errors should set ERROR status.
    4xx client errors are not server failures.
    """
    middleware = TraceContextMiddleware(mock_get_response)
    request = request_factory.get("/test/")
    response = HttpResponse(status=404)
    mock_span = Mock()
    mock_span_context = Mock()
    mock_span_context.trace_id = 0x1234567890ABCDEF1234567890ABCDEF
    mock_span.get_span_context.return_value = mock_span_context
    request._observe_kit_span = mock_span
    request._observe_kit_span_context_manager = MagicMock()

    middleware.process_response(request, response)

    # 4xx should NOT set error status per OTel semantic conventions
    mock_span.set_status.assert_not_called()


def test_process_response_enriches_span(
    request_factory: RequestFactory, mock_get_response: Mock, reset_context: None
) -> None:
    """Test that process_response enriches span."""
    middleware = TraceContextMiddleware(mock_get_response)
    request = request_factory.get("/test/")
    response = HttpResponse(status=200)
    mock_span = Mock()
    mock_span_context = Mock()
    mock_span_context.trace_id = 0x1234567890ABCDEF1234567890ABCDEF
    mock_span.get_span_context.return_value = mock_span_context
    # Use MagicMock for context manager which has __exit__ defined
    mock_context_manager = Mock()
    mock_context_manager.__exit__ = Mock()
    request._observe_kit_span = mock_span
    request._observe_kit_span_context_manager = mock_context_manager

    with patch("observe_kit.otel.middleware.enrich_span") as mock_enrich:
        middleware.process_response(request, response)

        mock_enrich.assert_called_once_with(mock_span)
        # The context manager's __exit__ is called to properly end the span
        mock_context_manager.__exit__.assert_called_once()


def test_process_response_adds_trace_id_header(
    request_factory: RequestFactory, mock_get_response: Mock, reset_context: None
) -> None:
    """Test that process_response adds X-Trace-Id header."""
    middleware = TraceContextMiddleware(mock_get_response)
    request = request_factory.get("/test/")
    response = HttpResponse(status=200)
    mock_span = Mock()
    mock_span_context = Mock()
    # Set up the span context to return a specific trace_id
    mock_span_context.trace_id = 0x1234567890ABCDEF1234567890ABCDEF
    mock_span.get_span_context.return_value = mock_span_context
    request._observe_kit_span = mock_span
    request._observe_kit_span_context_manager = MagicMock()

    middleware.process_response(request, response)

    # The trace ID should be formatted as 32-char hex from the span context
    assert response.get("X-Trace-Id") == "1234567890abcdef1234567890abcdef"


def test_process_response_uses_context_manager(
    request_factory: RequestFactory, mock_get_response: Mock, reset_context: None
) -> None:
    """Test that process_response uses context manager to properly end span."""
    middleware = TraceContextMiddleware(mock_get_response)
    request = request_factory.get("/test/")
    response = HttpResponse(status=200)
    mock_span = Mock()
    mock_span_context = Mock()
    mock_span_context.trace_id = 0x1234567890ABCDEF1234567890ABCDEF
    mock_span.get_span_context.return_value = mock_span_context
    # Use MagicMock for context manager which has __exit__ defined
    mock_context_manager = MagicMock()
    request._observe_kit_span = mock_span
    request._observe_kit_span_context_manager = mock_context_manager

    middleware.process_response(request, response)

    # Context manager's __exit__ should be called to properly detach context
    mock_context_manager.__exit__.assert_called_once_with(None, None, None)


def test_process_response_handles_missing_span(
    request_factory: RequestFactory, mock_get_response: Mock, reset_context: None
) -> None:
    """Test that process_response handles missing span gracefully."""
    middleware = TraceContextMiddleware(mock_get_response)
    request = request_factory.get("/test/")
    response = HttpResponse(status=200)
    # No _observe_kit_span attribute

    result = middleware.process_response(request, response)

    assert result == response


def test_process_response_handles_exception(
    request_factory: RequestFactory, mock_get_response: Mock, reset_context: None
) -> None:
    """Test that process_response handles exceptions gracefully."""
    middleware = TraceContextMiddleware(mock_get_response)
    request = request_factory.get("/test/")
    response = HttpResponse(status=200)
    mock_span = Mock()
    mock_span.set_attribute.side_effect = Exception("Test")
    request._observe_kit_span = mock_span

    with patch("observe_kit.otel.middleware.logger") as mock_logger:
        result = middleware.process_response(request, response)

        mock_logger.warning.assert_called_once()
        assert result == response


def _target_and_attrs(
    request_factory: RequestFactory, mock_get_response: Mock, url: str
) -> tuple[str, str]:
    middleware = TraceContextMiddleware(mock_get_response)
    request = request_factory.get(url)
    with patch("observe_kit.otel.middleware.trace.get_tracer") as get_tracer:
        span = MagicMock()
        get_tracer.return_value.start_as_current_span.return_value.__enter__.return_value = span
        middleware.process_request(request)
    attrs = {c.args[0]: c.args[1] for c in span.set_attribute.call_args_list}
    return attrs["http.target"], repr(attrs)


def test_http_target_does_not_leak_query_secrets(
    request_factory: RequestFactory, mock_get_response: Mock, reset_context: None
) -> None:
    target, everything = _target_and_attrs(
        request_factory,
        mock_get_response,
        "/ok?email=alice@example.com&token=SECRETTOKEN&password=hunter2&page=2",
    )
    for leaked in ("SECRETTOKEN", "hunter2", "alice@example.com"):
        assert leaked not in everything
    assert target == "/ok?email=a%2A%2A%2A%40example.com&token=REDACTED&password=REDACTED&page=2"


def test_http_target_without_query_unchanged(
    request_factory: RequestFactory, mock_get_response: Mock, reset_context: None
) -> None:
    target, _ = _target_and_attrs(request_factory, mock_get_response, "/plain/path/")
    assert target == "/plain/path/"


def test_http_target_repeated_keys_and_encoded_values(
    request_factory: RequestFactory, mock_get_response: Mock, reset_context: None
) -> None:
    target, everything = _target_and_attrs(
        request_factory,
        mock_get_response,
        "/s?tag=a&tag=b&q=hello%20world&email=bob%40example.com&TOKEN=x%2Fy&token=z&%74oken=enc",
    )
    assert target == (
        "/s?tag=a&tag=b&q=hello+world&email=b%2A%2A%2A%40example.com"
        "&TOKEN=REDACTED&token=REDACTED&token=REDACTED"
    )
    assert "x%2Fy" not in everything


def test_http_target_redacts_aws_and_google_signature_keys(
    request_factory: RequestFactory, mock_get_response: Mock, reset_context: None
) -> None:
    keys = ["X-Amz-Signature", "X-Amz-Credential", "X-Amz-Security-Token", "AWSAccessKeyId",
            "Signature", "sig", "X-Goog-Signature"]  # fmt: skip
    query = "&".join(f"{k}=sekret{i}" for i, k in enumerate(keys))
    target, everything = _target_and_attrs(request_factory, mock_get_response, f"/f?q=ok&{query}")
    assert "sekret" not in everything
    assert target == "/f?q=ok&" + "&".join(f"{k}=REDACTED" for k in keys)


def test_http_target_too_many_fields_redacts_query_without_aborting_span(
    request_factory: RequestFactory, mock_get_response: Mock, reset_context: None
) -> None:
    query = "&".join(f"f{i}=v{i}" for i in range(1001)) + "&token=SECRETTOKEN"
    target, everything = _target_and_attrs(request_factory, mock_get_response, f"/big?{query}")
    assert target == "/big?REDACTED"
    assert "SECRETTOKEN" not in everything


@pytest.fixture
def no_provider() -> Iterator[None]:
    """Make the middleware see the API's placeholder tracer, whatever other tests installed."""
    from opentelemetry import trace

    placeholder = trace.ProxyTracer("x")  # always a ProxyTracer, even if a provider is installed
    with patch("observe_kit.otel.middleware.trace.get_tracer", return_value=placeholder):
        yield


@pytest.mark.usefixtures("no_provider")
def test_no_provider_gives_valid_trace_id_and_no_warning(
    request_factory: RequestFactory, mock_get_response: Mock, caplog: pytest.LogCaptureFixture
) -> None:
    """With no tracer provider installed: no warning, and a usable 32-char trace id (#317)."""
    import logging

    from observe_kit.context import get_request_context

    caplog.set_level(logging.DEBUG)
    middleware = TraceContextMiddleware(mock_get_response)
    request = request_factory.get("/test/")
    middleware.process_request(request)
    trace_id = get_request_context().trace_id
    response = middleware.process_response(request, HttpResponse())
    assert trace_id is not None and len(trace_id) == 32
    assert response["X-Trace-Id"] == trace_id
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


@pytest.mark.usefixtures("no_provider")
def test_no_provider_leaves_global_provider_untouched(
    request_factory: RequestFactory, mock_get_response: Mock
) -> None:
    """The bare provider is private: the one-shot global slot stays free (#317)."""
    from opentelemetry import trace

    before = trace.get_tracer_provider()
    middleware = TraceContextMiddleware(mock_get_response)
    request = request_factory.get("/test/")
    with patch.object(trace, "set_tracer_provider", wraps=trace.set_tracer_provider) as spy:
        middleware.process_request(request)
        middleware.process_response(request, HttpResponse())
    spy.assert_not_called()
    assert trace.get_tracer_provider() is before
