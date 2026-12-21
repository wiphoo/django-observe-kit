"""Redis command tracing, metrics and slow or failed command logs.

Needs the ``django-observe-kit[redis]`` extra.
"""

import importlib
import logging
import time
from typing import Any, Awaitable, Callable, Optional

from opentelemetry import trace
from opentelemetry.trace import TracerProvider

from observe_kit.metrics.redis import observe_redis
from observe_kit.otel.config import ConfigurationError
from observe_kit.otel.safe_tracer import DROP, SafeTracerProvider
from observe_kit.redis_keys import (
    command_label,
    key_prefix_enabled,
    safe_key_prefix,
    set_key_prefix_enabled,
)

logger = logging.getLogger("observe_kit.redis")

_DROPPED = ("redis.search.", "redis.create_index.")
_BLOCKING = frozenset(
    "BLPOP BRPOP BLMOVE BRPOPLPUSH BZPOPMIN BZPOPMAX BLMPOP BZMPOP WAIT XREAD XREADGROUP".split()
)
_FAILURE_LOG_INTERVAL = 10.0
_PIPELINE = "PIPELINE"
# (module, class, method, fixed label or None for args[0], async)
_TARGETS: tuple[tuple[str, str, str, Optional[str], bool], ...] = (
    ("redis", "Redis", "execute_command", None, False),
    ("redis.client", "Pipeline", "immediate_execute_command", None, False),
    ("redis.client", "Pipeline", "execute", _PIPELINE, False),
    ("redis.cluster", "RedisCluster", "execute_command", None, False),
    ("redis.cluster", "ClusterPipeline", "execute", _PIPELINE, False),
    ("redis.asyncio", "Redis", "execute_command", None, True),
    ("redis.asyncio.client", "Pipeline", "immediate_execute_command", None, True),
    ("redis.asyncio.client", "Pipeline", "execute", _PIPELINE, True),
    ("redis.asyncio.cluster", "RedisCluster", "execute_command", None, True),
    ("redis.asyncio.cluster", "ClusterPipeline", "execute", _PIPELINE, True),
)

_initialized = False
_slow_ms = 100.0
_wrapped: list[tuple[Any, str]] = []
_last_failure_log: dict[type, float] = {}

_Wrapper = Callable[[Callable[..., Any], Any, tuple[Any, ...], dict[str, Any]], Any]


def _rewrite(key: str, value: Any) -> Any:
    return DROP if key.startswith(_DROPPED) else value


def _record(
    label: Optional[str], args: tuple[Any, ...], seconds: float, error: Optional[Exception]
) -> None:
    """Metrics and logs for one call. Never raises: bookkeeping must not break the call."""
    try:
        failed = False
        if error is not None:
            from redis.exceptions import WatchError

            failed = not isinstance(error, WatchError)
        command = label or command_label(args[0] if args else None)
        observe_redis(command, "error" if failed else "ok", seconds)
        extra: dict[str, Any] = {"redis_command": command, "duration_ms": round(seconds * 1000, 1)}
        if label is None and len(args) > 1 and key_prefix_enabled():
            prefix = safe_key_prefix(command, args[1])
            if prefix is not None:
                extra["key_prefix"] = prefix
                trace.get_current_span().set_attribute("redis.key_prefix", prefix)
        if failed:
            kind = type(error)
            now = time.monotonic()
            last = _last_failure_log.get(kind)
            if last is None or now - last >= _FAILURE_LOG_INTERVAL:
                _last_failure_log[kind] = now
                extra["error"] = kind.__name__
                logger.error("redis command failed", extra=extra)
        elif error is None and seconds * 1000 >= _slow_ms and command not in _BLOCKING:
            logger.warning("redis command slow", extra=extra)
    except Exception:
        pass


def _sync_wrapper(label: Optional[str]) -> _Wrapper:
    def wrapper(
        wrapped: Callable[..., Any], instance: Any, args: tuple[Any, ...], kwargs: dict[str, Any]
    ) -> Any:
        start = time.perf_counter()
        try:
            result = wrapped(*args, **kwargs)
        except Exception as error:
            _record(label, args, time.perf_counter() - start, error)
            raise
        _record(label, args, time.perf_counter() - start, None)
        return result

    return wrapper


def _async_wrapper(label: Optional[str]) -> _Wrapper:
    async def wrapper(
        wrapped: Callable[..., Awaitable[Any]],
        instance: Any,
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
    ) -> Any:
        start = time.perf_counter()
        try:
            result = await wrapped(*args, **kwargs)
        except Exception as error:
            _record(label, args, time.perf_counter() - start, error)
            raise
        _record(label, args, time.perf_counter() - start, None)
        return result

    return wrapper


def _wrap_commands() -> None:
    from wrapt import wrap_function_wrapper

    for module, cls, method, label, is_async in _TARGETS:
        try:
            owner = getattr(importlib.import_module(module), cls)
            getattr(owner, method)
        except (ImportError, AttributeError):
            continue  # not in this redis-py version
        wrapper = _async_wrapper(label) if is_async else _sync_wrapper(label)
        wrap_function_wrapper(owner, method, wrapper)
        _wrapped.append((owner, method))


def _unwrap_commands() -> None:
    from opentelemetry.instrumentation.utils import unwrap

    while _wrapped:
        unwrap(*_wrapped.pop())


def init_redis(
    slow_ms: float = 100.0,
    key_prefix: bool = False,
    tracer_provider: Optional[TracerProvider] = None,
) -> None:
    """Trace, count and time Redis commands without recording keys, values, arguments
    or error messages.

    A failed command records the exception type only. Commands taking ``slow_ms`` or
    longer log ``redis command slow`` (blocking commands excepted); failures log
    ``redis command failed`` at most once per exception type per 10 seconds. Redis
    instrumentation set up earlier is replaced. With ``tracer_provider=None`` the global
    provider is used.

    Raises ``ConfigurationError`` if the extra is missing.
    """
    global _initialized, _slow_ms
    if _initialized:
        return
    if slow_ms < 0:
        raise ConfigurationError("slow_ms must be >= 0.")
    try:
        import redis  # noqa: F401
        import wrapt  # noqa: F401
        from opentelemetry.instrumentation.redis import RedisInstrumentor
    except ImportError as error:
        raise ConfigurationError(
            "Redis tracing needs the extra: install django-observe-kit[redis]."
        ) from error

    instrumentor = RedisInstrumentor()
    if instrumentor.is_instrumented_by_opentelemetry:
        instrumentor.uninstrument()
    _slow_ms = slow_ms
    try:
        # Wrapped before the instrumentor, so ours runs inside its span.
        _wrap_commands()
        instrumentor.instrument(tracer_provider=SafeTracerProvider(tracer_provider, _rewrite))
    except Exception:
        _unwrap_commands()
        raise
    set_key_prefix_enabled(key_prefix)
    _initialized = True


def _reset_for_tests() -> None:
    global _initialized, _slow_ms
    _initialized = False
    _slow_ms = 100.0
    _last_failure_log.clear()
    set_key_prefix_enabled(False)
    try:
        from opentelemetry.instrumentation.redis import RedisInstrumentor
    except ImportError:
        return
    instrumentor = RedisInstrumentor()
    if instrumentor.is_instrumented_by_opentelemetry:
        instrumentor.uninstrument()
    _unwrap_commands()
