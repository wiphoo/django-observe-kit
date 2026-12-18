"""A tracer for third-party instrumentors that controls what their spans record."""

from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from typing import Any, Optional

from opentelemetry import trace
from opentelemetry.trace import Status, StatusCode

DROP: object = object()
"""Returned by a ``rewrite`` callable to leave an attribute off the span."""

Rewrite = Callable[[str, Any], Any]


def _apply(rewrite: Rewrite, key: str, value: Any) -> Any:
    # A failing rewrite must not reach the instrumented call; the value is left out.
    try:
        return rewrite(key, value)
    except Exception:
        return DROP


class _SafeSpan:
    def __init__(self, span: trace.Span, rewrite: Rewrite) -> None:
        self._span = span
        self._rewrite = rewrite

    def set_attribute(self, key: str, value: Any) -> None:
        value = _apply(self._rewrite, key, value)
        if value is not DROP:
            self._span.set_attribute(key, value)

    def set_attributes(self, attributes: Mapping[str, Any]) -> None:
        for key, value in attributes.items():
            self.set_attribute(key, value)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._span, name)


class _SafeTracer(trace.Tracer):
    def __init__(self, tracer: trace.Tracer, rewrite: Rewrite) -> None:
        self._tracer = tracer
        self._rewrite = rewrite

    def start_span(self, *args: Any, **kwargs: Any) -> trace.Span:
        return self._tracer.start_span(*args, **kwargs)

    @contextmanager
    def start_as_current_span(  # type: ignore[override]
        self, name: str, *args: Any, **kwargs: Any
    ) -> Iterator[Any]:
        # Instrumentors can build the name from query text, so it is rewritten too.
        name = _apply(self._rewrite, "span.name", name)
        if name is DROP:
            name = "db"
        # The SDK would record the exception message; only its type is recorded here.
        kwargs.update(record_exception=False, set_status_on_exception=False)
        with self._tracer.start_as_current_span(name, *args, **kwargs) as span:
            try:
                yield _SafeSpan(span, self._rewrite)
            except Exception as error:
                kind = type(error).__name__
                span.set_attribute("error.type", kind)
                span.set_status(Status(StatusCode.ERROR, kind))
                raise


class SafeTracerProvider(trace.TracerProvider):
    """Wrap ``provider`` so that span attributes and names pass through ``rewrite``.

    ``rewrite(key, value)`` returns the value to record, or ``DROP``. It is also called
    with the key ``"span.name"``. With ``provider=None`` the global provider is used.
    """

    def __init__(self, provider: Optional[trace.TracerProvider], rewrite: Rewrite) -> None:
        self._provider = provider
        self._rewrite = rewrite

    def get_tracer(
        self,
        instrumenting_module_name: str,
        instrumenting_library_version: Optional[str] = None,
        schema_url: Optional[str] = None,
        attributes: Any = None,
        **_kwargs: Any,  # in the base signature since OpenTelemetry 1.46
    ) -> trace.Tracer:
        tracer = trace.get_tracer(
            instrumenting_module_name, instrumenting_library_version, self._provider, schema_url
        )
        return _SafeTracer(tracer, self._rewrite)
