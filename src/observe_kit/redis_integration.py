"""Redis command tracing.

Needs the ``django-observe-kit[redis]`` extra.
"""

from typing import Any, Optional

from opentelemetry.trace import TracerProvider

from observe_kit.otel.config import ConfigurationError
from observe_kit.otel.safe_tracer import DROP, SafeTracerProvider
from observe_kit.redis_keys import set_key_prefix_enabled

_DROPPED = ("redis.search.", "redis.create_index.")

_initialized = False


def _rewrite(key: str, value: Any) -> Any:
    return DROP if key.startswith(_DROPPED) else value


def init_redis(
    slow_ms: float = 100.0,
    key_prefix: bool = False,
    tracer_provider: Optional[TracerProvider] = None,
) -> None:
    """Trace Redis commands without recording keys, values, arguments or error messages.

    A failed command records the exception type only. Redis instrumentation set up
    earlier is replaced. With ``tracer_provider=None`` the global provider is used.

    Raises ``ConfigurationError`` if the extra is missing.
    """
    global _initialized
    if _initialized:
        return
    if slow_ms < 0:
        raise ConfigurationError("slow_ms must be >= 0.")
    try:
        import redis  # noqa: F401
        from opentelemetry.instrumentation.redis import RedisInstrumentor
    except ImportError as error:
        raise ConfigurationError(
            "Redis tracing needs the extra: install django-observe-kit[redis]."
        ) from error

    instrumentor = RedisInstrumentor()
    if instrumentor.is_instrumented_by_opentelemetry:
        instrumentor.uninstrument()
    set_key_prefix_enabled(key_prefix)
    # Task 4 wraps command execution for metrics and logs just before this call.
    instrumentor.instrument(tracer_provider=SafeTracerProvider(tracer_provider, _rewrite))
    _initialized = True


def _reset_for_tests() -> None:
    global _initialized
    _initialized = False
    set_key_prefix_enabled(False)
    try:
        from opentelemetry.instrumentation.redis import RedisInstrumentor
    except ImportError:
        return
    instrumentor = RedisInstrumentor()
    if instrumentor.is_instrumented_by_opentelemetry:
        instrumentor.uninstrument()
