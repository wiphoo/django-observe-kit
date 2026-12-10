"""PostgreSQL query tracing for psycopg and psycopg2.

Needs the ``django-observe-kit[postgres]`` extra and one of the two drivers.
"""

import importlib
import re
from typing import Any, Optional

from opentelemetry.trace import TracerProvider

from observe_kit.otel.config import ConfigurationError
from observe_kit.otel.safe_tracer import DROP, SafeTracerProvider
from observe_kit.otel.sql import scrub_sql

_INSTRUMENTORS = (("psycopg", "PsycopgInstrumentor"), ("psycopg2", "Psycopg2Instrumentor"))
_LEADING_WORD = re.compile(r"[A-Za-z_]*")
_INSTALL_HINT = "Install django-observe-kit[postgres] and psycopg or psycopg2."

_initialized = False
# Tracer classes whose get_operation_name is wrapped, with the original method.
_originals: dict[type, Any] = {}


def _limit_operation_name(tracer_class: type) -> None:
    """Make ``tracer_class`` report only the leading word of the operation name.

    Upstream takes the first token of the SQL as written and records it on metrics,
    which do not pass through the tracer. It also raises ``IndexError`` for a query
    made only of whitespace or a comment.
    """
    if tracer_class in _originals:
        return
    original = tracer_class.__dict__["get_operation_name"]

    def get_operation_name(self: Any, cursor: Any, args: Any) -> str:
        try:
            match = _LEADING_WORD.match(original(self, cursor, args))
        except Exception:
            return ""
        return match.group() if match else ""

    _originals[tracer_class] = original
    setattr(tracer_class, "get_operation_name", get_operation_name)


def _rewrite(key: str, value: Any) -> Any:
    if key == "span.name":
        # The instrumentation names a span after the first token of the SQL.
        match = _LEADING_WORD.match(value)
        return (match and match.group()) or "postgresql"
    if key in ("db.statement", "db.query.text"):
        if isinstance(value, bytes):
            return scrub_sql(value.decode("utf-8", "replace"))
        # str() of any other object can quote the SQL in a way scrub_sql keeps.
        return scrub_sql(value) if isinstance(value, str) else DROP
    if key == "db.statement.parameters" or key.startswith("db.query.parameter."):
        return DROP
    return value


def init_postgres(tracer_provider: Optional[TracerProvider] = None) -> None:
    """Trace every query made through psycopg or psycopg2, with values hidden.

    Literals in the SQL are recorded as ``?``, query parameters are not recorded, and a
    failed query records the exception type without its message. Call it before the
    first database connection is opened. Instrumentation set up earlier for these
    drivers is replaced. With ``tracer_provider=None`` the global provider is used.

    Raises ``ConfigurationError`` if the extra or both drivers are missing, or if the
    installed instrumentation version is not supported.
    """
    global _initialized
    if _initialized:
        return

    provider = SafeTracerProvider(tracer_provider, _rewrite)
    instrumentors = []
    for driver, class_name in _INSTRUMENTORS:
        try:
            importlib.import_module(driver)
        except ImportError:
            continue
        try:
            module = importlib.import_module(f"opentelemetry.instrumentation.{driver}")
        except ImportError as error:
            raise ConfigurationError(
                f"Cannot import the {driver} instrumentation. {_INSTALL_HINT}"
            ) from error
        # Before any instrument() call, so that a failure here leaves no driver traced.
        try:
            _limit_operation_name(module.CursorTracer)
        except (AttributeError, KeyError) as error:
            raise ConfigurationError(
                f"This version of opentelemetry-instrumentation-{driver} is not supported."
            ) from error
        instrumentors.append(getattr(module, class_name)())

    if not instrumentors:
        raise ConfigurationError(f"No PostgreSQL driver found. {_INSTALL_HINT}")
    for instrumentor in instrumentors:
        if instrumentor.is_instrumented_by_opentelemetry:
            instrumentor.uninstrument()
        instrumentor.instrument(tracer_provider=provider)
    _initialized = True


def _reset_for_tests() -> None:
    global _initialized
    _initialized = False
    for tracer_class, original in _originals.items():
        setattr(tracer_class, "get_operation_name", original)
    _originals.clear()
