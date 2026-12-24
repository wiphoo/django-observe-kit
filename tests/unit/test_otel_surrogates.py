"""A lone surrogate must not cost an OTLP export batch.

UTF-8 cannot encode it, so protobuf rejects the log body or span name, and with it
every other record of the batch.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from typing import Any

import pytest
from django.http import HttpResponse
from django.test import RequestFactory
from opentelemetry.exporter.otlp.proto.common._log_encoder import encode_logs
from opentelemetry.exporter.otlp.proto.common.trace_encoder import encode_spans
from opentelemetry.sdk._logs import LoggerProvider
from opentelemetry.sdk._logs import export as logs_export
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from observe_kit.context import get_request_context, reset_request_context, set_request_context
from observe_kit.log_sanitize import _PLACEHOLDER
from observe_kit.otel.config import SpanNamer, _SafeOTelLogHandler, enrich_span
from observe_kit.otel.middleware import TraceContextMiddleware
from observe_kit.otel.sanitize import record_context_exit_exception
from observe_kit.pii_rules import PiiConfig, get_pii_config, set_pii_config

# Renamed between SDK releases.
LogExporter = getattr(logs_export, "InMemoryLogRecordExporter", None) or getattr(
    logs_export, "InMemoryLogExporter"
)

BAD = "\ud800"
FFFD = "�"


@pytest.fixture(autouse=True, params=["NONE", "BASIC"])
def level(request: pytest.FixtureRequest) -> Iterator[str]:
    original = get_pii_config()
    set_pii_config(PiiConfig(levels={"logs": request.param, "otel": request.param}))
    reset_request_context()
    yield request.param
    set_pii_config(original)
    reset_request_context()


class _Unprintable:
    """An ``extra`` object whose ``repr`` holds a surrogate."""

    def __repr__(self) -> str:
        return f"repr {BAD}"


def _export(
    *calls: Any,
    name: str = "surrogate-test",
    encode: bool = True,
    formatter: logging.Formatter | None = None,
) -> tuple[list[Any], list[logging.LogRecord]]:
    """Log through the real handler; return the exported records and what others got."""
    exporter = LogExporter()
    provider = LoggerProvider(shutdown_on_exit=False)
    provider.add_log_record_processor(logs_export.SimpleLogRecordProcessor(exporter))
    seen: list[logging.LogRecord] = []
    other = logging.Handler()
    other.emit = seen.append  # type: ignore[method-assign]
    log = logging.getLogger(name)
    handler = _SafeOTelLogHandler(logger_provider=provider)
    handler.setFormatter(formatter)
    log.handlers = [handler, other]
    log.propagate = False
    log.setLevel(logging.DEBUG)
    try:
        for call in calls:
            call(log)
    finally:
        log.handlers = []
    batch = exporter.get_finished_logs()
    if encode:
        encode_logs(batch).SerializeToString()  # what the OTLP exporter does with a batch
    return [item.log_record for item in batch], seen


@pytest.mark.parametrize(
    "call",
    [
        lambda log: log.info(f"message {BAD}"),
        lambda log: log.info("argument %s", BAD),
        lambda log: log.info("mapping %(a)s", {"a": BAD}),
        lambda log: log.info({"key": [BAD]}),
        lambda log: log.info({BAD: "value"}),
        lambda log: log.info(ValueError(BAD)),
    ],
    ids=["message", "arg", "mapping-arg", "dict-message", "dict-key", "object-message"],
)
def test_surrogate_in_a_log_record_is_replaced(call: Any) -> None:
    (bad, good), _ = _export(call, lambda log: log.info("neighbour"))

    assert FFFD in str(bad.body)
    assert BAD not in str(bad.body)
    assert good.body == "neighbour"


def test_surrogates_in_extra_exception_and_logger_name_are_replaced() -> None:
    def call(log: logging.Logger) -> None:
        try:
            raise ValueError(f"boom {BAD}")
        except ValueError:
            log.exception("failed", extra={"field": BAD, "obj": _Unprintable()})

    (record,), _ = _export(call, name=f"name{BAD}")

    assert record.attributes["field"] == FFFD
    assert record.attributes["obj"] == f"repr {FFFD}"
    assert record.attributes["exception.message"] == f"boom {FFFD}"
    assert FFFD in record.attributes["exception.stacktrace"]


def test_other_handlers_receive_the_original_record() -> None:
    argument = [BAD]
    nested = {"k": BAD}

    _, (seen,) = _export(lambda log: log.info("%s " + BAD, argument, extra={"nested": nested}))

    assert seen.msg == "%s " + BAD
    assert seen.args == (argument,)
    assert argument == [BAD]
    assert seen.__dict__["nested"] is nested
    assert nested == {"k": BAD}


def test_surrogates_in_observe_kit_span_data_are_replaced(monkeypatch: pytest.MonkeyPatch) -> None:
    exporter = InMemorySpanExporter()
    provider = TracerProvider(shutdown_on_exit=False)
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    tracer = provider.get_tracer("surrogates")
    monkeypatch.setattr("observe_kit.otel.middleware.trace.get_tracer", lambda *_: tracer)

    middleware = TraceContextMiddleware(lambda request: HttpResponse())
    request = RequestFactory().get("/path/")
    request.method = f"GET{BAD}"
    middleware.process_request(request)
    middleware.process_exception(request, ValueError(f"boom {BAD}"))
    middleware.process_response(request, HttpResponse(status=404))

    with tracer.start_as_current_span(
        "other", record_exception=False, set_status_on_exception=False
    ) as span:
        record_context_exit_exception(span, ValueError(BAD))
        context = get_request_context()
        context.tenant_id = BAD
        context.route = f"route {BAD}"
        set_request_context(context)
        enrich_span(span)
        SpanNamer().update_span_name(span, request)

    spans = exporter.get_finished_spans()
    payload = encode_spans(spans)
    payload.SerializeToString()
    request_span, other = spans
    assert FFFD in request_span.name
    assert request_span.attributes["http.request.method"] == f"GET{FFFD}"
    assert FFFD in request_span.status.description
    assert request_span.events[0].attributes["exception.message"] == f"boom {FFFD}"
    assert other.name == f"route {FFFD}"
    assert other.attributes["tenant.id"] == FFFD
    assert other.events[0].attributes["exception.message"] == FFFD
    # An encoder drops an attribute it cannot encode: none may be missing.
    exported = payload.resource_spans[0].scope_spans[0].spans[0].attributes
    assert {a.key for a in exported} == set(request_span.attributes)


class _SurrogateStr:
    def __str__(self) -> str:
        return f"key {BAD}"


class _Broken:
    def __str__(self) -> str:
        raise RuntimeError("broken __str__")

    __repr__ = __str__


@pytest.mark.parametrize(
    "message",
    [
        {("x", "y"): "value"},
        {"a": [{(("x",), "y"): "value"}]},
        {(BAD,): "value"},
        {frozenset({("x", BAD)}): "value"},
        {_SurrogateStr(): "value"},
        {_Broken(): "value"},
    ],
    ids=["tuple", "nested-tuple", "surrogate-tuple", "frozenset", "object-str", "broken-str"],
)
def test_any_dict_key_is_exported_without_raising(message: Any, level: str) -> None:
    (record, good), _ = _export(lambda log: log.info(message), lambda log: log.info("neighbour"))

    # Above NONE the field rules redact the whole entry of a key that cannot be printed.
    redacted = level == "BASIC" and any(isinstance(key, _Broken) for key in message)
    assert ("[Filtered]" if redacted else "value") in str(record.body)
    assert good.body == "neighbour"


@pytest.mark.parametrize(
    "message",
    [{BAD: 1, "\ud801": 2, FFFD: 3}, {1: 1, "1": 2, "other": 3}],
    ids=["equal-after-replacement", "equal-as-text"],
)
def test_keys_that_become_equal_keep_every_entry(message: Any) -> None:
    (record,), _ = _export(lambda log: log.info(message))

    assert sorted(record.body.values()) == [1, 2, 3]


def _deep(depth: int = 5000) -> list[Any]:
    node: list[Any] = []
    for _ in range(depth):
        node = [node]
    return node


@pytest.mark.parametrize(
    "call",
    [
        lambda log: log.info(_deep()),
        lambda log: log.info(memoryview(bytes(4)).cast("B", [2, 2])),
        lambda log: log.info({"key": _Broken()}),
    ],
    ids=["too-deep", "2d-memoryview", "broken-repr"],
)
def test_a_value_that_cannot_be_walked_never_raises_into_the_caller(call: Any) -> None:
    # Neither raised before surrogate replacement. Protobuf cannot encode them (nor
    # could it before), so only the caller and the next record are checked.
    exported, _ = _export(call, lambda log: log.info("neighbour"), encode=False)

    assert exported[-1].body == "neighbour"


class _BrokenStr:
    def __repr__(self) -> str:
        raise RuntimeError("broken repr")


@pytest.mark.parametrize(
    "extra",
    [{"value": _deep()}, {"value": _BrokenStr()}, {"value": {"k": _BrokenStr()}}],
    ids=["too-deep", "broken-repr", "nested-broken-repr"],
)
def test_an_extra_that_cannot_be_turned_into_text_never_raises_into_the_caller(
    extra: dict[str, Any], level: str
) -> None:
    exported, _ = _export(
        lambda log: log.info("message", extra={**extra, "after": object()}),
        lambda log: log.info("neighbour"),
        encode=False,
    )

    assert exported[-1].body == "neighbour"
    if level != "NONE":  # above NONE a placeholder record is exported instead
        return
    assert exported[0].body == "message"
    assert exported[0].attributes["value"] == "<unprintable>"
    assert str(exported[0].attributes["after"]).startswith("<object object")  # still coerced


class _BrokenStrOnly:
    def __str__(self) -> str:
        raise RuntimeError("broken str")


@pytest.mark.parametrize(
    "call",
    [
        lambda log: log.info("value %s", _BrokenStrOnly()),
        lambda log: log.info("value %s", _BrokenStr()),
        lambda log: log.info("%d", "x"),
        lambda log: log.info("%s %s", "only one"),
        lambda log: log.info("no placeholder", "extra arg"),
        lambda log: log.info("value %s", _deep(200_000)),
        lambda log: log.info(_BrokenStrOnly()),
    ],
    ids=[
        "broken-str-arg",
        "broken-repr-arg",
        "bad-format",
        "too-few-args",
        "too-many-args",
        "too-deep-arg",
        "broken-str-message",
    ],
)
def test_a_message_that_cannot_be_formatted_never_raises_into_the_caller(
    call: Any, level: str
) -> None:
    exported, _ = _export(call, lambda log: log.info("neighbour"), encode=False)

    assert exported[-1].body == "neighbour"
    # NONE exports a fixed placeholder. Above NONE the sanitizer decides, as before: its
    # placeholder, or the scrubbed text when it can format the message itself.
    (broken,) = exported[:-1]
    if level == "NONE":
        assert broken.body == "<unprintable>"
    else:
        assert broken.body == _PLACEHOLDER or str(broken.body).startswith("value ")


class _BrokenStrError(Exception):
    def __str__(self) -> str:
        raise RuntimeError("broken str")


def _raise_and_log(exc: BaseException, message: str = "failed", *args: Any) -> Any:
    def call(log: logging.Logger) -> None:
        try:
            raise exc
        except BaseException:
            log.exception(message, *args, stack_info=True)

    return call


@pytest.mark.parametrize(
    "call",
    [
        _raise_and_log(ValueError(_BrokenStrOnly())),
        _raise_and_log(ValueError("fine"), "value %s", _BrokenStrOnly()),
        _raise_and_log(ValueError(_BrokenStrOnly()), "bad format %d", "x"),
    ],
    ids=["first-arg-broken-str", "broken-str-message-arg", "bad-format"],
)
def test_logging_an_exception_with_unprintable_text_never_raises_into_the_caller(
    call: Any, level: str
) -> None:
    exported, _ = _export(call, lambda log: log.info("neighbour"), encode=False)

    assert exported[-1].body == "neighbour"
    (failed,) = exported[:-1]
    assert "broken str" not in str(failed.attributes)
    assert "broken str" not in str(failed.body)
    if level == "NONE":
        assert failed.attributes["exception.type"] in {"ValueError", "_BrokenStrError"}


class _BadGetMessageRecord(logging.LogRecord):
    def getMessage(self) -> str:  # noqa: N802
        raise RuntimeError("broken getMessage SECRET")


class _BadFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        raise RuntimeError("broken format SECRET")


def test_a_record_class_whose_getmessage_raises_never_raises_into_the_caller(level: str) -> None:
    original = logging.getLogRecordFactory()
    logging.setLogRecordFactory(
        lambda *a, **k: _BadGetMessageRecord(*a, **k)  # type: ignore[no-untyped-call]
    )
    try:
        exported, seen = _export(
            lambda log: log.info("hello %s", "SECRET"),
            lambda log: log.info("neighbour"),
            encode=False,
        )
    finally:
        logging.setLogRecordFactory(original)

    assert len(exported) == 2  # each exactly once
    assert "SECRET" not in str(exported[0].body) + str(exported[0].attributes)
    assert exported[0].body == ("<unprintable>" if level == "NONE" else _PLACEHOLDER)
    assert seen[0].msg == "hello %s"  # the caller's record is not changed


def test_a_handler_formatter_that_raises_never_raises_into_the_caller() -> None:
    exported, seen = _export(
        lambda log: log.info("hello %s", "SECRET"),
        lambda log: log.info("neighbour"),
        encode=False,
        formatter=_BadFormatter(),
    )

    assert len(exported) == 2  # each exactly once
    assert exported[0].body == "<unprintable>"
    assert "SECRET" not in str(exported[0].attributes)
    assert seen[0].msg == "hello %s"
