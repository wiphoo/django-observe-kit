"""Edge case tests for logging filters."""

import logging

import pytest

pytestmark = pytest.mark.skipif(
    not __import__("importlib.util").util.find_spec("django"), reason="django not installed"
)


def test_request_context_filter_applies_context() -> None:
    """Test that RequestContextFilter applies context to log record."""
    from observe_kit.context import RequestContext, reset_request_context, set_request_context
    from observe_kit.logging.filters import RequestContextFilter

    reset_request_context()
    context = RequestContext()
    context.method = "GET"
    context.path = "/test"
    context.trace_id = "trace-123"
    set_request_context(context)

    filter_instance = RequestContextFilter()
    record = logging.LogRecord(
        name="test", level=logging.INFO, pathname="", lineno=0, msg="test", args=(), exc_info=None
    )

    result = filter_instance.filter(record)

    assert result is True
    assert record.method == "GET"
    assert record.path == "/test"
    assert record.trace_id == "trace-123"


def test_request_context_filter_with_empty_context() -> None:
    """Test RequestContextFilter with empty context."""
    from observe_kit.context import reset_request_context
    from observe_kit.logging.filters import RequestContextFilter

    reset_request_context()

    filter_instance = RequestContextFilter()
    record = logging.LogRecord(
        name="test", level=logging.INFO, pathname="", lineno=0, msg="test", args=(), exc_info=None
    )

    result = filter_instance.filter(record)

    assert result is True
    # Should not raise error even with empty context


def _record() -> logging.LogRecord:
    return logging.LogRecord(
        name="t", level=logging.INFO, pathname="", lineno=0, msg="m", args=(), exc_info=None
    )


def test_filter_omits_request_fields_outside_a_request() -> None:
    from observe_kit.context import reset_request_context
    from observe_kit.logging.filters import RequestContextFilter

    reset_request_context()
    record = _record()
    RequestContextFilter().filter(record)

    for key in (
        "method", "path", "route", "status", "tenant_id", "user_id", "trace_id", "span_id",
        "duration_ms", "db_queries", "db_time_ms",
    ):  # fmt: skip
        assert not hasattr(record, key), key


def test_filter_keeps_trace_ids_outside_a_request() -> None:
    from observe_kit.context import RequestContext, reset_request_context, set_request_context
    from observe_kit.logging.filters import RequestContextFilter

    reset_request_context()
    set_request_context(RequestContext(trace_id="t" * 32, span_id="s" * 16))
    record = _record()
    RequestContextFilter().filter(record)

    assert (record.trace_id, record.span_id) == ("t" * 32, "s" * 16)  # type: ignore[attr-defined]
    assert not hasattr(record, "method")
    assert not hasattr(record, "db_queries")


def test_filter_keeps_null_fields_inside_a_request() -> None:
    from observe_kit.context import RequestContext, reset_request_context, set_request_context
    from observe_kit.logging.filters import RequestContextFilter

    reset_request_context()
    set_request_context(RequestContext(method="GET", path="/x"))
    record = _record()
    RequestContextFilter().filter(record)

    assert record.tenant_id is None  # type: ignore[attr-defined]
    assert record.db_queries == 0  # type: ignore[attr-defined]


def test_filter_does_not_overwrite_caller_fields() -> None:
    from observe_kit.context import RequestContext, reset_request_context, set_request_context
    from observe_kit.logging.filters import RequestContextFilter

    reset_request_context()
    set_request_context(RequestContext(method="GET", status=None))
    record = _record()
    record.status = 404  # type: ignore[attr-defined]
    RequestContextFilter().filter(record)

    assert record.status == 404  # type: ignore[attr-defined]


def test_get_log_extra_has_only_event_and_caller_fields() -> None:
    from observe_kit.context import RequestContext, reset_request_context, set_request_context
    from observe_kit.logging.filters import get_log_extra

    reset_request_context()
    set_request_context(RequestContext(method="GET", trace_id="abc"))

    assert get_log_extra("e", a=1, b=None) == {"event": "e", "a": 1, "b": None}
