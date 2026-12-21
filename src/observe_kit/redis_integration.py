"""Redis command tracing, metrics and slow or failed command logs.

Needs the ``django-observe-kit[redis]`` extra.
"""

import contextlib
import gc
import importlib
import logging
import re
import sys
import time
import types
from contextvars import ContextVar
from typing import Any, Awaitable, Callable, Optional

from opentelemetry import trace
from opentelemetry.trace import TracerProvider

from observe_kit.metrics.redis import observe_redis
from observe_kit.otel.config import ConfigurationError
from observe_kit.otel.safe_tracer import DROP, SafeTracerProvider
from observe_kit.redis_keys import (
    _KEY_FIRST,
    _SUBCOMMANDS,
    command_label,
    key_prefix_enabled,
    safe_key_prefix,
    set_key_prefix_enabled,
)

logger = logging.getLogger("observe_kit.redis")

_DROPPED = ("redis.search.", "redis.create_index.")
_BLOCKING = frozenset(
    "BLPOP BRPOP BLMOVE BRPOPLPUSH BZPOPMIN BZPOPMAX BLMPOP BZMPOP WAIT WAITAOF XREAD "
    "XREADGROUP".split()
)
# Commands a pipelined statement line may start with (see ``_statement``).
_KNOWN_COMMANDS = (
    _KEY_FIRST
    | _BLOCKING
    | frozenset(_SUBCOMMANDS)
    | frozenset(
        "PING ECHO AUTH HELLO SELECT QUIT RESET MULTI EXEC DISCARD WATCH UNWATCH KEYS SCAN "
        "HSCAN SSCAN ZSCAN DBSIZE INFO TIME FLUSHDB FLUSHALL EVAL EVALSHA EVAL_RO EVALSHA_RO "
        "FCALL FCALL_RO PUBLISH SPUBLISH RENAME RENAMENX MSET MSETNX GETSET GETRANGE SETRANGE "
        "STRLEN PSETEX INCRBYFLOAT HKEYS HVALS HLEN HEXISTS HSETNX HMSET HINCRBYFLOAT HSTRLEN "
        "LINDEX LINSERT LREM LSET LTRIM LPOS LMOVE LPUSHX RPUSHX RPOPLPUSH SPOP SRANDMEMBER "
        "SMOVE SINTER SUNION SDIFF SINTERSTORE SUNIONSTORE SDIFFSTORE SMISMEMBER ZRANGEBYSCORE "
        "ZREVRANGE ZREVRANGEBYSCORE ZRANK ZREVRANK ZCOUNT ZREMRANGEBYSCORE ZREMRANGEBYRANK "
        "ZPOPMIN ZPOPMAX ZMSCORE ZRANDMEMBER XACK XDEL XTRIM XREVRANGE XCLAIM XAUTOCLAIM "
        "XPENDING EXPIREAT PEXPIREAT EXPIRETIME DUMP RESTORE COPY MOVE SORT TOUCH PFADD "
        "PFCOUNT PFMERGE GEOADD GEODIST GEOPOS GEOSEARCH SETBIT GETBIT BITCOUNT BITPOS BITOP "
        "BITFIELD ZUNIONSTORE ZINTERSTORE ZDIFFSTORE ZUNION ZINTER ZDIFF LCS SUBSCRIBE "
        "PSUBSCRIBE UNSUBSCRIBE PUNSUBSCRIBE SSUBSCRIBE SUNSUBSCRIBE".split()
    )
)
# Module commands such as ``JSON.SET``, for known module prefixes only.
_MODULE_COMMAND = re.compile(r"(?:BF|CF|CMS|FT|GRAPH|JSON|TDIGEST|TOPK|TS)\.[A-Z]{1,24}")
_SPAN_NAMES = frozenset({"redis", "redis.search", "redis.create_index"})
_STATEMENTS = frozenset({"db.statement", "db.query.text"})
_FAILURE_LOG_INTERVAL = 10.0
_PIPELINE = "PIPELINE"
# (module, class, method, fixed label or None for args[0], async, own span)
_TARGETS: tuple[tuple[str, str, str, Optional[str], bool, bool], ...] = (
    ("redis", "Redis", "execute_command", None, False, False),
    ("redis.client", "Pipeline", "immediate_execute_command", None, False, False),
    ("redis.client", "Pipeline", "execute", _PIPELINE, False, False),
    ("redis.cluster", "RedisCluster", "execute_command", None, False, False),
    ("redis.cluster", "ClusterPipeline", "execute", _PIPELINE, False, False),
    # WATCH and commands run while watching in a cluster transaction; the instrumentor
    # gives them no span, so this one opens its own.
    ("redis.cluster", "TransactionStrategy", "_immediate_execute_command", None, False, True),
    ("redis.asyncio", "Redis", "execute_command", None, True, False),
    ("redis.asyncio.client", "Pipeline", "immediate_execute_command", None, True, False),
    ("redis.asyncio.client", "Pipeline", "execute", _PIPELINE, True, False),
    ("redis.asyncio.cluster", "RedisCluster", "execute_command", None, True, False),
    ("redis.asyncio.cluster", "ClusterPipeline", "execute", _PIPELINE, True, False),
    (
        "redis.asyncio.cluster",
        "TransactionStrategy",
        "_immediate_execute_command",
        None,
        True,
        True,
    ),
)
# Clients RedisInstrumentor.instrument_client() can wrap (pipelines subclass Redis).
_CLIENT_CLASSES = (
    ("redis.client", "Redis"),
    ("redis.asyncio.client", "Redis"),
    ("redis.cluster", "RedisCluster"),
    ("redis.asyncio.cluster", "RedisCluster"),
    ("redis.multidb.client", "MultiDBClient"),
    ("redis.asyncio.multidb.client", "MultiDBClient"),
)
_CLIENT_FLAG = "_is_instrumented_by_opentelemetry"

_initialized = False
_slow_ms = 100.0
_tracer: Optional[trace.Tracer] = None
_wrapped: list[tuple[Any, str]] = []
_last_failure_log: dict[type, float] = {}
_saved_instrument_client: Any = None
# Set while a pipeline runs: a redirected cluster pipeline retries each command through
# the client's execute_command, which belongs to the pipeline's record.
_in_pipeline: ContextVar[bool] = ContextVar("observe_kit_redis_in_pipeline", default=False)
_NO_SCOPE = contextlib.nullcontext()

_Wrapper = Callable[[Callable[..., Any], Any, tuple[Any, ...], dict[str, Any]], Any]


def _known_command(word: str) -> bool:
    return word in _KNOWN_COMMANDS or _MODULE_COMMAND.fullmatch(word) is not None


def _statement(text: str) -> str:
    """``SET usersmith v`` -> ``SET ? ?``; one line per pipelined command.

    A line after the first is labelled only when it starts with a known command, because
    a command string may itself hold a newline (``"SET user\nsmith v"``).
    """
    lines = []
    for index, line in enumerate(text.split("\n")):
        words = line.split()
        if words and (index == 0 or _known_command(words[0].upper())):
            label = command_label(line)
            used = 1 if label == "_OTHER" else len(label.split())
            lines.append(label + " ?" * (len(words) - used))
        else:
            lines.append(" ".join("?" * len(words)))
    return "\n".join(lines)


def _rewrite(key: str, value: Any) -> Any:
    if key.startswith(_DROPPED):
        return DROP
    if key == "span.name":
        # A pipeline span is named after its first command.
        return value if value in _SPAN_NAMES else command_label(value)
    if key in _STATEMENTS:
        return _statement(value) if isinstance(value, str) else DROP
    return value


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
            # The raw first argument: a combined "SET k" string gives no prefix.
            prefix = safe_key_prefix(args[0], args[1])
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


@contextlib.contextmanager
def _scope(label: Optional[str], args: tuple[Any, ...]) -> Any:
    """Around a pipeline: its inner retries record nothing. Else: a span of our own."""
    from opentelemetry.instrumentation.utils import (
        is_instrumentation_enabled,
        suppress_instrumentation,
    )

    if label == _PIPELINE:
        token = _in_pipeline.set(True)
        try:
            with suppress_instrumentation():  # no instrumentor span for the retries either
                yield
        finally:
            _in_pipeline.reset(token)
    elif _tracer is not None and is_instrumentation_enabled():
        name = command_label(args[0] if args else None)
        with _tracer.start_as_current_span(name, kind=trace.SpanKind.CLIENT) as span:
            span.set_attribute("db.system", "redis")
            yield
    else:
        yield


def _sync_wrapper(label: Optional[str], own_span: bool) -> _Wrapper:
    def wrapper(
        wrapped: Callable[..., Any], instance: Any, args: tuple[Any, ...], kwargs: dict[str, Any]
    ) -> Any:
        if _in_pipeline.get():
            return wrapped(*args, **kwargs)
        with _scope(label, args) if label or own_span else _NO_SCOPE:
            start = time.perf_counter()
            try:
                result = wrapped(*args, **kwargs)
            except Exception as error:
                _record(label, args, time.perf_counter() - start, error)
                raise
            _record(label, args, time.perf_counter() - start, None)
            return result

    return wrapper


def _async_wrapper(label: Optional[str], own_span: bool) -> _Wrapper:
    async def wrapper(
        wrapped: Callable[..., Awaitable[Any]],
        instance: Any,
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
    ) -> Any:
        if _in_pipeline.get():
            return await wrapped(*args, **kwargs)
        with _scope(label, args) if label or own_span else _NO_SCOPE:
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

    for module, cls, method, label, is_async, own_span in _TARGETS:
        try:
            owner = getattr(importlib.import_module(module), cls)
            getattr(owner, method)
        except (ImportError, AttributeError):
            continue  # not in this redis-py version
        wrapper = (_async_wrapper if is_async else _sync_wrapper)(label, own_span)
        wrap_function_wrapper(owner, method, wrapper)
        _wrapped.append((owner, method))


def _unwrap_commands() -> None:
    from opentelemetry.instrumentation.utils import unwrap

    while _wrapped:
        unwrap(*_wrapped.pop())


def _wrapper_of(obj: Any) -> Any:
    """The wrapper function of a wrapt function wrapper, else ``None``.

    The type is checked first, so lazy objects are not evaluated. A wrapt proxy does not
    forward ``_self_*`` names to the wrapped object, so reading it is safe with both the
    compiled and the pure-Python wrapt.
    """
    import wrapt

    if not issubclass(type(obj), getattr(wrapt, "BaseObjectProxy", wrapt.ObjectProxy)):
        return None
    try:
        return obj._self_wrapper
    except AttributeError:
        return None


def _is_otel_layer(obj: Any) -> bool:
    module = getattr(_wrapper_of(obj), "__module__", None)
    return str(module).startswith("opentelemetry.instrumentation.redis")


def _strip_otel_layers(owner: Any, method: str) -> int:
    """Remove OpenTelemetry Redis layers that ``uninstrument()`` could not reach.

    ``uninstrument()`` only removes a layer that is outermost. When another library (for
    example Sentry) patched the method on top of it by plain assignment, the OpenTelemetry
    layer stays inside that patch. It is found through wrapt function wrappers and closure
    cells and spliced out of whatever holds it.
    """
    removed = 0
    if method not in vars(owner):
        return removed
    while _is_otel_layer(vars(owner)[method]):
        setattr(owner, method, vars(owner)[method].__wrapped__)
        removed += 1
    stack: list[Any] = [vars(owner)[method]]
    seen: set[int] = set()
    while stack:
        func = stack.pop()
        if id(func) in seen:
            continue
        seen.add(id(func))
        if _wrapper_of(func) is not None:
            while _is_otel_layer(func.__wrapped__):
                func.__wrapped__ = func.__wrapped__.__wrapped__
                removed += 1
            stack.append(func.__wrapped__)
        elif type(func) is types.FunctionType:
            for cell in func.__closure__ or ():
                try:
                    inner = cell.cell_contents
                except ValueError:  # empty cell
                    continue
                while _is_otel_layer(inner):
                    cell.cell_contents = inner = inner.__wrapped__
                    removed += 1
                stack.append(inner)
    return removed


def _instrumented_client(obj: Any) -> bool:
    """Whether ``instrument_client()`` layers are still on this client.

    ``uninstrument_client()`` leaves the flag set but puts plain bound methods back, so a
    client is counted only while one of its own attributes is something else.
    """
    attrs = vars(obj)
    if not attrs.get(_CLIENT_FLAG):
        return False
    for method in ("execute_command", "pipeline"):
        if method in attrs and type(attrs[method]) is not types.MethodType:
            return True
    return False


def _find_instrumented_client(classes: tuple[type, ...]) -> bool:
    is_client: dict[type, bool] = {}  # issubclass on these Protocol classes is slow
    for obj in gc.get_objects():
        kind = type(obj)
        if kind not in is_client:
            is_client[kind] = issubclass(kind, classes)
        if is_client[kind] and _instrumented_client(obj):
            return True
    return False


def _check_client_instrumentation() -> None:
    """Refuse to start while a client carries ``instrument_client()`` instrumentation.

    ``gc.get_objects()`` is scanned and matched on type only, so no other object is
    evaluated. Objects frozen with ``gc.freeze()`` are not seen. Changes nothing.
    """
    classes = []
    for module, name in _CLIENT_CLASSES:
        cls = getattr(sys.modules.get(module), name, None)  # not imported: no instances
        if isinstance(cls, type):
            classes.append(cls)
    try:
        hit = _find_instrumented_client(tuple(classes))
        if hit:
            gc.collect()  # a dropped client can wait for the cycle collector
            hit = _find_instrumented_client(tuple(classes))
    except Exception as error:
        logger.warning(
            "init_redis could not check Redis clients for "
            "RedisInstrumentor().instrument_client() (%s); a client instrumented that way "
            "keeps its own spans",
            type(error).__name__,
        )
        return
    if hit:
        raise ConfigurationError(
            "A Redis client is instrumented with RedisInstrumentor().instrument_client(). "
            "Remove that call, or create the client after init_redis(): init_redis "
            "instruments every Redis client."
        )


def _disable_instrument_client() -> None:
    from opentelemetry.instrumentation.redis import RedisInstrumentor

    global _saved_instrument_client
    if _saved_instrument_client is None:
        _saved_instrument_client = vars(RedisInstrumentor)["instrument_client"]
        RedisInstrumentor.instrument_client = staticmethod(_skip_instrument_client)  # type: ignore[method-assign]


def _skip_instrument_client(*args: Any, **kwargs: Any) -> None:
    logger.warning(
        "RedisInstrumentor.instrument_client() does nothing after init_redis(); "
        "init_redis already instruments every Redis client"
    )


def init_redis(
    slow_ms: float = 100.0,
    key_prefix: bool = False,
    tracer_provider: Optional[TracerProvider] = None,
) -> None:
    """Trace, count and time Redis commands without recording keys, values, arguments
    or error messages.

    A failed command records the exception type only. Commands taking ``slow_ms`` or
    longer log ``redis command slow`` (blocking commands excepted); failures log
    ``redis command failed`` at most once per exception type per 10 seconds.
    ``RedisInstrumentor().instrument()`` set up earlier is replaced. With
    ``tracer_provider=None`` the global provider is used.

    Raises ``ConfigurationError`` if the extra is missing, or, before changing anything,
    if a client is instrumented with ``RedisInstrumentor().instrument_client()``.
    """
    global _initialized, _slow_ms, _tracer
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
    _check_client_instrumentation()  # before anything is changed

    instrumentor = RedisInstrumentor()
    if instrumentor.is_instrumented_by_opentelemetry:
        instrumentor.uninstrument()
    for module, cls, method, *_ in _TARGETS:
        try:
            _strip_otel_layers(getattr(importlib.import_module(module), cls), method)
        except Exception:  # never fail init over this; a missing target is fine too
            continue
    _slow_ms = slow_ms
    provider = SafeTracerProvider(tracer_provider, _rewrite)
    _tracer = provider.get_tracer(__name__)
    try:
        # Wrapped before the instrumentor, so ours runs inside its span.
        _wrap_commands()
        instrumentor.instrument(tracer_provider=provider)
    except Exception:
        _unwrap_commands()
        raise
    _disable_instrument_client()
    set_key_prefix_enabled(key_prefix)
    _initialized = True


def _reset_for_tests() -> None:
    global _initialized, _slow_ms, _saved_instrument_client, _tracer
    _initialized = False
    _slow_ms = 100.0
    _tracer = None
    _last_failure_log.clear()
    set_key_prefix_enabled(False)
    try:
        from opentelemetry.instrumentation.redis import RedisInstrumentor
    except ImportError:
        return
    if _saved_instrument_client is not None:
        RedisInstrumentor.instrument_client = _saved_instrument_client  # type: ignore[method-assign]
        _saved_instrument_client = None
    instrumentor = RedisInstrumentor()
    if instrumentor.is_instrumented_by_opentelemetry:
        instrumentor.uninstrument()
    _unwrap_commands()
