from typing import Any

import pytest
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import StatusCode

from observe_kit.otel.safe_tracer import DROP, SafeTracerProvider


def _rewrite(key: str, value: Any) -> Any:
    return DROP if key == "secret" else value


def _raising(key: str, value: Any) -> Any:
    raise RuntimeError("rewrite failed")


def _tracer(rewrite: Any = _rewrite) -> tuple[trace.Tracer, InMemorySpanExporter]:
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    return trace.get_tracer("test", tracer_provider=SafeTracerProvider(provider, rewrite)), exporter


def test_rewrites_both_setters() -> None:
    tracer, exporter = _tracer()
    with tracer.start_as_current_span("q") as span:
        span.set_attribute("secret", 1)
        span.set_attributes({"secret": 2, "kept": 3})
    (finished,) = exporter.get_finished_spans()
    assert dict(finished.attributes or {}) == {"kept": 3}


def test_exception_records_type_only() -> None:
    tracer, exporter = _tracer()
    with pytest.raises(ValueError, match="jane@x.com"):
        with tracer.start_as_current_span("q"):
            raise ValueError("jane@x.com")
    (finished,) = exporter.get_finished_spans()
    assert finished.status.status_code is StatusCode.ERROR
    assert finished.status.description == "ValueError"
    assert finished.events == ()
    assert dict(finished.attributes or {}) == {"error.type": "ValueError"}


def test_rewrite_failure_drops_attribute() -> None:
    tracer, exporter = _tracer(_raising)
    with tracer.start_as_current_span("q") as span:
        span.set_attribute("kept", 1)
        span.set_attributes({"other": 2})
    (finished,) = exporter.get_finished_spans()
    assert dict(finished.attributes or {}) == {}


@pytest.mark.parametrize(
    "rewrite,expected",
    [
        (lambda key, value: "SELECT" if key == "span.name" else value, "SELECT"),
        (_raising, "db"),
        (lambda key, value: DROP, "db"),
    ],
)
def test_span_name_is_rewritten(rewrite: Any, expected: str) -> None:
    tracer, exporter = _tracer(rewrite)
    with tracer.start_as_current_span("'jane@x.com'"):
        pass
    (finished,) = exporter.get_finished_spans()
    assert finished.name == expected
