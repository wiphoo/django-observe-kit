from __future__ import annotations

import contextlib
import copy
import logging
import threading
from collections.abc import Mapping, Sequence
from typing import Any, Dict, Optional
from urllib.parse import urlparse, urlunparse

from opentelemetry import trace
from opentelemetry.context import get_value
from opentelemetry.exporter.otlp.proto.http._log_exporter import OTLPLogExporter
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.sdk.trace.sampling import ALWAYS_ON, ParentBased, TraceIdRatioBased
from opentelemetry.trace import Span

from ..context import get_request_context
from ..log_sanitize import (
    LOG_RECORD_CORE_FIELDS,
    redacted_record,
    reduce_request_extra,
    replace_surrogates,
    sanitize_record,
    sanitizing,
)
from .sanitize import scrub_span_value

# SDK 1.46.0 stabilised the logs SDK as ``opentelemetry.sdk.logs``, deprecated
# ``opentelemetry.sdk._logs`` and deleted ``LoggingHandler`` (use the one in
# ``opentelemetry-instrumentation-logging``). SDK 1.45 only has the old
# layout, with the handler in the SDK. Try the new one first.
_BODY_TYPES = (type(None), bool, bytes, int, float, str, Sequence, Mapping)
_LOG_HANDLER_KWARGS: Dict[str, Any]
try:
    from opentelemetry.instrumentation.logging.handler import LoggingHandler
    from opentelemetry.logs import get_logger_provider, set_logger_provider
    from opentelemetry.sdk.logs import LoggerProvider
    from opentelemetry.sdk.logs.export import BatchLogRecordProcessor

    # The SDK's old handler always added ``code.*`` attributes; this one makes it opt-in.
    _LOG_HANDLER_KWARGS = {"log_code_attributes": True}
except ImportError:  # opentelemetry-sdk < 1.46
    from opentelemetry._logs import get_logger_provider, set_logger_provider

    # ``unused-ignore``: which of these mypy flags depends on the installed SDK.
    from opentelemetry.sdk._logs import LoggerProvider, LoggingHandler  # type: ignore[assignment,attr-defined,no-redef,unused-ignore]
    from opentelemetry.sdk._logs.export import BatchLogRecordProcessor  # type: ignore[no-redef,unused-ignore]

    _LOG_HANDLER_KWARGS = {}

logger = logging.getLogger(__name__)
_TRACING_INITIALIZED = False
_LOG_EXPORT_INITIALIZED = False
_OTEL_LOG_HANDLER_ATTR = "_observe_kit_otel_handler"

_SUPPRESS_KEY: Optional[str]
try:
    # Private. The SDK's processors set it while they call an exporter.
    from opentelemetry.context import _SUPPRESS_INSTRUMENTATION_KEY

    _SUPPRESS_KEY = _SUPPRESS_INSTRUMENTATION_KEY
except ImportError:
    _SUPPRESS_KEY = None
# Fallback without the key: the loggers the OTLP exporters and their transports use.
_EXPORT_PATH_LOGGERS = frozenset({"opentelemetry", "urllib3", "requests", "grpc"})
# The thread ``sentry-sdk`` sends its envelopes on.
_SENTRY_SENDER_THREAD = "sentry-sdk.BackgroundWorker"


class ConfigurationError(ValueError):
    """Raised when configuration is invalid."""

    pass


def _normalize_otlp_http_endpoint(endpoint: Optional[str], signal: str) -> Optional[str]:
    """Return a signal-specific OTLP HTTP endpoint.

    Accepts either a base OTLP HTTP endpoint like ``http://host:4318`` or an
    explicit signal path like ``http://host:4318/v1/traces``.
    """
    if endpoint is None:
        return None

    parsed = urlparse(endpoint)
    path = parsed.path.rstrip("/")

    if path.endswith(f"/v1/{signal}"):
        return endpoint

    for known_signal in ("traces", "logs"):
        suffix = f"/v1/{known_signal}"
        if path.endswith(suffix):
            new_path = path[: -len(suffix)] + f"/v1/{signal}"
            return urlunparse(parsed._replace(path=new_path))

    if path in ("", "/"):
        return urlunparse(parsed._replace(path=f"/v1/{signal}"))

    return endpoint


def _is_otel_log_attribute_value(value: Any) -> bool:
    """Check whether a log attribute is OTEL-compatible."""
    scalar_types = (type(None), bool, bytes, int, float, str)
    if isinstance(value, scalar_types):
        return True
    if isinstance(value, Mapping):
        return all(
            isinstance(key, str) and _is_otel_log_attribute_value(item)
            for key, item in value.items()
        )
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        return all(_is_otel_log_attribute_value(item) for item in value)
    return False


def _is_from_export(record: logging.LogRecord) -> bool:
    """Whether the record comes from an export, so exporting it could loop forever."""
    if _SUPPRESS_KEY is None:
        return record.name.split(".", 1)[0] in _EXPORT_PATH_LOGGERS
    return bool(get_value(_SUPPRESS_KEY))


def _is_from_sentry_send(record: logging.LogRecord) -> bool:
    """Whether the record was logged while Sentry sent data, such as ``urllib3`` lines.

    A failed export is a Sentry event, so exporting what sending it logs, and failing
    again, would loop forever.
    """
    return (record.threadName or threading.current_thread().name) == _SENTRY_SENDER_THREAD


_UNPRINTABLE = "<unprintable>"


class _SafeOTelLogHandler(LoggingHandler):
    """LoggingHandler that sanitizes records and coerces extras into OTEL-safe values.

    Works on a copy of the LogRecord so that other handlers in the logging chain
    receive the original, unmodified record. The copy is sanitized at the ``logs``
    PII level (see :mod:`observe_kit.log_sanitize`).

    Lone surrogate characters in the exported record become U+FFFD.

    Records logged while telemetry is being exported, or on the thread Sentry sends
    from, are not exported; other handlers still receive them.
    """

    def emit(self, record: logging.LogRecord) -> None:
        if _is_from_export(record) or _is_from_sentry_send(record):
            return
        if not sanitizing():
            self._emit_coerced(reduce_request_extra(record))
            return
        try:
            clean = sanitize_record(
                record,
                format_exception=logging.Formatter().formatException,
                exception_attributes=True,
            )
            self._emit_coerced(clean)
        except Exception:  # noqa: BLE001 - never raise into the caller's log call
            # ``handleError`` would print the raw record, so send a placeholder or nothing.
            with contextlib.suppress(Exception):
                self._emit_coerced(redacted_record(record))

    def _emit_coerced(self, record: logging.LogRecord) -> None:
        record = copy.copy(record)
        for key, value in list(vars(record).items()):
            if key.startswith("_") or key in LOG_RECORD_CORE_FIELDS:
                continue
            try:
                if not _is_otel_log_attribute_value(value):
                    setattr(record, key, repr(value))
            except Exception:  # noqa: BLE001 - too deep, or a failing ``repr``; never reach the caller
                setattr(record, key, _UNPRINTABLE)
        # Make the body here what the SDK would make it, to replace surrogates in it.
        if record.args or not isinstance(record.msg, _BODY_TYPES):
            try:
                record.msg = record.getMessage()
            except Exception:  # noqa: BLE001 - bad format, failing ``__str__``, too deep; never reach the caller
                record.msg = _UNPRINTABLE
            record.args = None
        record.msg = replace_surrogates(record.msg)
        record.name = replace_surrogates(record.name)
        record.levelname = replace_surrogates(record.levelname)
        super().emit(record)

    def format(self, record: logging.LogRecord) -> str:
        # The SDK formats the body with this handler's formatter; a failing one must not
        # reach the caller, and its output for such a record is not safe to export.
        try:
            return super().format(record)
        except Exception:  # noqa: BLE001
            return _UNPRINTABLE

    def _translate(self, record: logging.LogRecord) -> Any:
        try:
            return self._translate_body(record)
        except Exception:  # noqa: BLE001 - e.g. a record class whose ``getMessage`` raises
            # Nothing was exported yet (the SDK translates before it emits): export a
            # placeholder record instead, with no text taken from the failing one.
            fallback = redacted_record(record)
            fallback.msg = _UNPRINTABLE
            return self._translate_body(fallback)

    def _translate_body(self, record: logging.LogRecord) -> Any:
        body = record.msg
        if (
            self.formatter
            or record.args
            or isinstance(body, str)
            or not isinstance(body, _BODY_TYPES)
        ):
            return super()._translate(record)
        # The handler of SDK >= 1.46 turns a non-string ``msg`` into a string; the SDK's
        # kept structured bodies (dict, list, numbers), so do the same. Hide ``msg`` from
        # it (the record is our copy): ``str()`` raises on very deep nesting or a broken
        # ``__repr__``, and at ``NONE`` that would reach the caller's log call.
        record.msg = ""
        translated = super()._translate(record)
        translated.body = body
        return translated

    def _get_attributes(self, record: logging.LogRecord) -> Any:
        # Private SDK hook: the only place that also sees what it takes from ``exc_info``.
        # It returns ``attributes`` (SDK < 1.46) or ``(attributes, event_name)``.
        try:
            result = super()._get_attributes(record)
        except Exception:  # noqa: BLE001 - e.g. an exception whose first argument has a failing __str__
            # Never raise into the caller: export without the exception message and stack
            # trace (they need that text), keeping only the exception type.
            exc_type = record.exc_info[0] if record.exc_info else None
            bare = copy.copy(record)
            bare.exc_info = None
            result = super()._get_attributes(bare)
            if exc_type is not None:
                (result[0] if isinstance(result, tuple) else result)["exception.type"] = (
                    exc_type.__qualname__
                )
        if isinstance(result, tuple):
            return (replace_surrogates(result[0]), *result[1:])
        return replace_surrogates(result)

    def flush(self) -> None:
        """Do nothing; export is left to the LoggerProvider.

        Its processor exports periodically. Only a provider with
        ``shutdown_on_exit=True`` (the default) also exports at exit, and only
        when atexit runs, so not after ``os._exit``.

        The SDK's ``flush()`` starts a non-daemon ``force_flush`` thread, and
        ``logging.config.dictConfig`` (run by ``django.setup()``) calls it. Records
        that keep that thread's queue filled can stop it from ever finishing. The
        interpreter joins it before running atexit, so the provider's shutdown never
        runs and the process cannot exit.
        """


class OTelLogRecordSanitizer(logging.Filter):
    """Legacy ``logging.Filter`` that coerces unsupported ``extra`` values.

    Pre-PR-#3, this was the public sanitiser attached via
    ``handler.addFilter(OTelLogRecordSanitizer())``. The new
    :class:`_SafeOTelLogHandler` is the canonical implementation used by
    :func:`init_tracing`, but this filter is preserved (no-arg constructor,
    real ``Filter`` subclass) so downstream code that imported the public
    name and called the no-arg form keeps working without surprise.

    Coerces non-OTEL-safe attribute values to their ``repr()`` so the
    OpenTelemetry log exporter never sees a value it can't serialise.
    Returns ``True`` so the record is always forwarded to the next handler.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        for key, value in list(vars(record).items()):
            if key.startswith("_") or key in LOG_RECORD_CORE_FIELDS:
                continue
            try:
                if not _is_otel_log_attribute_value(value):
                    setattr(record, key, repr(value))
            except Exception:  # noqa: BLE001 - too deep, or a failing ``repr``; never reach the caller
                setattr(record, key, _UNPRINTABLE)
        return True


def _validate_service_name(service_name: str) -> None:
    """Validate service name."""
    if not service_name or not isinstance(service_name, str):
        raise ConfigurationError("service_name must be a non-empty string")
    if len(service_name) > 255:
        raise ConfigurationError("service_name must be 255 characters or less")
    if not service_name.replace("_", "").replace("-", "").replace(".", "").isalnum():
        raise ConfigurationError(
            "service_name must contain only alphanumeric characters, hyphens, underscores, and dots"
        )


def _validate_endpoint(endpoint: Optional[str]) -> None:
    """Validate OTLP endpoint URL."""
    if endpoint is None:
        return
    if not isinstance(endpoint, str):
        raise ConfigurationError("endpoint must be a string or None")
    try:
        parsed = urlparse(endpoint)
        if not parsed.scheme:
            raise ConfigurationError(
                "endpoint must be a valid URL with scheme (http:// or https://)"
            )
        if parsed.scheme not in ("http", "https"):
            raise ConfigurationError("endpoint scheme must be http or https")
    except Exception as e:
        if isinstance(e, ConfigurationError):
            raise
        raise ConfigurationError(f"endpoint must be a valid URL: {e}") from e


def _validate_resource_attributes(resource_attributes: Optional[Dict[str, str]]) -> None:
    """Validate resource attributes."""
    if resource_attributes is None:
        return
    if not isinstance(resource_attributes, dict):
        raise ConfigurationError("resource_attributes must be a dictionary")
    for key, value in resource_attributes.items():
        if not isinstance(key, str):
            raise ConfigurationError(
                f"resource_attributes keys must be strings, got {type(key).__name__}"
            )
        if not isinstance(value, str):
            raise ConfigurationError(
                f"resource_attributes values must be strings, "
                f"got {type(value).__name__} for key '{key}'"
            )


def _init_otel_log_export(resource: Resource, endpoint: Optional[str]) -> None:
    """Wire up an OTEL log exporter so Python log records are shipped alongside traces.

    Uses the same resource attributes and base endpoint as the tracer so that
    log records in ClickHouse's ``otel_logs`` table carry a matching
    ``ServiceName`` and can be correlated with traces via ``TraceId``.

    Base OTLP HTTP endpoints are normalized to signal-specific paths so logs
    go to ``/v1/logs`` and traces go to ``/v1/traces``.
    """
    global _LOG_EXPORT_INITIALIZED

    if _LOG_EXPORT_INITIALIZED:
        current_provider = get_logger_provider()
        if isinstance(current_provider, LoggerProvider):
            _ensure_otel_logging_handler(current_provider)
        logger.debug("otel log export already configured")
        return

    current_provider = get_logger_provider()
    if isinstance(current_provider, LoggerProvider):
        log_provider = current_provider
    else:
        log_provider = LoggerProvider(resource=resource)
        set_logger_provider(log_provider)

    log_endpoint = _normalize_otlp_http_endpoint(endpoint, "logs")
    if not _has_otlp_log_processor(log_provider, log_endpoint):
        log_exporter = OTLPLogExporter(endpoint=log_endpoint) if log_endpoint else OTLPLogExporter()
        log_provider.add_log_record_processor(BatchLogRecordProcessor(log_exporter))

    _ensure_otel_logging_handler(log_provider)
    _LOG_EXPORT_INITIALIZED = True
    logger.info("otel log export configured", extra={"endpoint": log_endpoint})


def _has_otlp_log_processor(provider: LoggerProvider, endpoint: Optional[str]) -> bool:
    multi_processor = getattr(provider, "_multi_log_record_processor", None)
    processors = getattr(multi_processor, "_log_record_processors", ())

    for processor in processors:
        if not isinstance(processor, BatchLogRecordProcessor):
            continue
        batch_processor = getattr(processor, "_batch_processor", None)
        exporter = getattr(batch_processor, "_exporter", None)
        if exporter is None:
            continue
        if getattr(exporter, "_endpoint", None) == endpoint:
            return True

    return False


def _ensure_otel_logging_handler(log_provider: LoggerProvider) -> None:
    root_logger = logging.getLogger()
    has_handler = any(
        isinstance(handler, LoggingHandler) and getattr(handler, _OTEL_LOG_HANDLER_ATTR, False)
        for handler in root_logger.handlers
    )
    if has_handler:
        return

    handler = _SafeOTelLogHandler(
        level=logging.NOTSET, logger_provider=log_provider, **_LOG_HANDLER_KWARGS
    )
    setattr(handler, _OTEL_LOG_HANDLER_ATTR, True)
    root_logger.addHandler(handler)


def init_tracing(
    service_name: str,
    resource_attributes: Optional[Dict[str, str]] = None,
    endpoint: Optional[str] = None,
    sample_rate: Optional[float] = None,
) -> None:
    """Configure the OpenTelemetry SDK with an OTLP HTTP exporter.

    Also sets up an OTEL log exporter (same endpoint, same resource) so that
    Python log records flow into ClickHouse's ``otel_logs`` table and appear
    in HyperDX alongside traces, correlated by ``TraceId``.

    Args:
        service_name: Name of the service (required, alphanumeric with
                      hyphens/underscores, max 255 chars)
        resource_attributes: Optional additional resource attributes
        endpoint: Optional OTLP HTTP endpoint URL (http/https). Base collector
                  URLs are normalized to ``/v1/traces`` and ``/v1/logs``.
        sample_rate: Optional trace sampling ratio (0.0–1.0). None means 100%
                     sampling (ParentBased(ALWAYS_ON)). Otherwise uses
                     ParentBased(TraceIdRatioBased)
                     so downstream services honour the sampling decision.

    Raises:
        ConfigurationError: If any configuration parameter is invalid
    """
    global _TRACING_INITIALIZED

    # Validate configuration
    _validate_service_name(service_name)
    _validate_endpoint(endpoint)
    _validate_resource_attributes(resource_attributes)

    if _TRACING_INITIALIZED:
        current_provider = get_logger_provider()
        if isinstance(current_provider, LoggerProvider):
            _ensure_otel_logging_handler(current_provider)
        logger.debug("otel tracer already configured", extra={"service": service_name})
        return

    attributes = {"service.name": service_name, **(resource_attributes or {})}
    resource = Resource.create(attributes)

    sampler = (
        ParentBased(TraceIdRatioBased(sample_rate))
        if sample_rate is not None and 0.0 <= sample_rate <= 1.0
        else ParentBased(ALWAYS_ON)
    )
    provider = TracerProvider(resource=resource, sampler=sampler)
    traces_endpoint = _normalize_otlp_http_endpoint(endpoint, "traces")
    exporter = OTLPSpanExporter(endpoint=traces_endpoint) if traces_endpoint else OTLPSpanExporter()
    processor = BatchSpanProcessor(exporter)
    provider.add_span_processor(processor)
    trace.set_tracer_provider(provider)
    logger.info(
        "otel tracer configured",
        extra={
            "service": service_name,
            "endpoint": traces_endpoint,
            "sample_rate": sample_rate if sample_rate is not None else 1.0,
        },
    )

    _TRACING_INITIALIZED = True
    _init_otel_log_export(resource=resource, endpoint=endpoint)


def enrich_span(span: Span) -> None:
    context = get_request_context()
    for key, value in context.as_attributes().items():
        if value is not None:
            span.set_attribute(key, scrub_span_value(value))


class SpanNamer:
    """Apply human-friendly names to request spans.

    Supports DRF ViewSet naming format: 'drf.<ViewSet>.<action>'
    """

    def __init__(self, default_route: str = "unknown") -> None:
        self.default_route = default_route

    def name_for_request(self, request: Any) -> str:
        # First check if context already has a route (e.g., from DRF detection)
        try:
            from ..context import get_request_context

            context = get_request_context()
            if context.route:
                return context.route
        except Exception:
            pass

        # Fallback to resolver_match
        route = getattr(request, "resolver_match", None)
        if route and getattr(route, "route", None):
            return str(route.route)
        if route and getattr(route, "view_name", None):
            return str(route.view_name)
        return getattr(request, "path", self.default_route)

    def update_span_name(self, span: Any, request: Any) -> None:
        """Update span name if route was detected later (e.g., in process_view)."""
        try:
            from ..context import get_request_context

            context = get_request_context()
            if context.route:
                span.update_name(scrub_span_value(context.route))
        except Exception:
            pass
