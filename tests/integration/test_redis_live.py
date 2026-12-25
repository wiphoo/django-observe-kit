"""``init_redis()`` against real Redis servers (see docker/compose/integration.yml).

Every test searches the recorded spans, logs and metrics for secret markers, and every
test that can also checks that the caller sees the same exception as without
``init_redis()``. Markers are built at run time so they are not in source context.
"""

import asyncio
import socket
import subprocess
import sys
from typing import Any

import pytest
import redis
import redis.asyncio
import redis.asyncio.retry
import redis.backoff
import redis.retry
from django.core.cache import caches
from django.test import override_settings

from tests.integration.conftest import ARG, KEY, REDIS_AUTH_PASSWORD, RUN, VALUE

pytestmark = pytest.mark.integration

DOWN = "secret" + "-444"
QUEUE = "secret" + "-q"
MARKERS = (ARG, KEY, VALUE, DOWN, QUEUE)


def _no_retry() -> redis.retry.Retry:
    """redis-py retries a failed connection with backoff (about 4 s); tests that fail on
    purpose turn that off. One test keeps the default client, which is what users run."""
    return redis.retry.Retry(redis.backoff.NoBackoff(), 0)


def _no_retry_async() -> redis.asyncio.retry.Retry:
    return redis.asyncio.retry.Retry(redis.backoff.NoBackoff(), 0)


def _closed_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _outcome(step: str, call: Any) -> tuple[str, str, str]:
    try:
        call()
    except Exception as exc:
        return step, type(exc).__name__, str(exc)
    return step, "ok", ""


async def _aoutcome(step: str, call: Any) -> tuple[str, str, str]:
    try:
        await call()
    except Exception as exc:
        return step, type(exc).__name__, str(exc)
    return step, "ok", ""


def _scenario(client: redis.Redis, port: int, closed_port: int) -> list[tuple[str, str, str]]:
    """Run the same steps with or without ``init_redis()``; return what the caller saw."""
    other = redis.Redis(port=port)
    key = f"scn:{KEY}-{RUN}"
    client.delete(f"{key}:list", f"{key}:watched")
    out = [_outcome("unknown command", lambda: client.execute_command("NOSUCHCMD", f"{ARG}-111"))]

    def wrong_type() -> None:
        client.lpush(f"{key}:list", VALUE)
        client.get(f"{key}:list")

    out.append(_outcome("wrong type", wrong_type))

    def failing_pipeline() -> None:
        pipe = client.pipeline()
        pipe.set(f"{key}:p", VALUE)
        pipe.execute_command("NOSUCHCMD", f"{ARG}-777")
        pipe.execute()

    out.append(_outcome("pipeline error", failing_pipeline))
    down = redis.Redis(port=closed_port, socket_connect_timeout=1, retry=_no_retry())
    out.append(_outcome("connection refused", lambda: down.get(f"k:{DOWN}")))

    def plain() -> None:
        client.set(f"{key}:n", VALUE)
        client.get(f"{key}:n")
        client.incr(f"{key}:count")

    out.append(_outcome("plain commands", plain))
    out.append(_outcome("blocking pop", lambda: client.blpop(f"q:{QUEUE}", timeout=1)))

    def watch_error() -> None:
        with client.pipeline() as pipe:
            pipe.watch(f"{key}:watched")
            other.set(f"{key}:watched", VALUE)
            pipe.multi()
            pipe.set(f"{key}:watched", "x")
            pipe.execute()

    out.append(_outcome("watch error", watch_error))
    return out


async def _ascenario(port: int, closed_port: int) -> list[tuple[str, str, str]]:
    client = redis.asyncio.Redis(port=port)
    other = redis.asyncio.Redis(port=port)
    down = redis.asyncio.Redis(port=closed_port, socket_connect_timeout=1, retry=_no_retry_async())
    key = f"ascn:{KEY}-{RUN}"
    try:
        await client.delete(f"{key}:list", f"{key}:watched")
        out = [
            await _aoutcome(
                "unknown command", lambda: client.execute_command("NOSUCHCMD", f"{ARG}-111")
            )
        ]

        async def wrong_type() -> None:
            await client.lpush(f"{key}:list", VALUE)
            await client.get(f"{key}:list")

        out.append(await _aoutcome("wrong type", wrong_type))

        async def failing_pipeline() -> None:
            async with client.pipeline() as pipe:
                pipe.set(f"{key}:p", VALUE)
                pipe.execute_command("NOSUCHCMD", f"{ARG}-777")
                await pipe.execute()

        out.append(await _aoutcome("pipeline error", failing_pipeline))
        out.append(await _aoutcome("connection refused", lambda: down.get(f"k:{DOWN}")))

        async def plain() -> None:
            await client.set(f"{key}:n", VALUE)
            await client.get(f"{key}:n")
            await client.incr(f"{key}:count")

        out.append(await _aoutcome("plain commands", plain))
        out.append(await _aoutcome("blocking pop", lambda: client.blpop(f"q:{QUEUE}", timeout=1)))

        async def watch_error() -> None:
            async with client.pipeline() as pipe:
                await pipe.watch(f"{key}:watched")
                await other.set(f"{key}:watched", VALUE)
                pipe.multi()
                pipe.set(f"{key}:watched", "x")
                await pipe.execute()

        out.append(await _aoutcome("watch error", watch_error))
        return out
    finally:
        for c in (client, other, down):
            await c.aclose()


def test_redis_service_is_counted(redis_port, redis_capture):
    redis_capture.start()
    client = redis.Redis(port=redis_port)
    client.set(f"smoke:{RUN}", "smoke-value")
    assert client.get(f"smoke:{RUN}") == b"smoke-value"
    assert redis_capture.total("SET") >= 1
    assert [s.name for s in redis_capture.spans()][:2] == ["SET", "GET"]


def test_sync_scenario_unchanged_and_leak_free(redis_port, redis_capture):
    closed = _closed_port()
    before = _scenario(redis.Redis(port=redis_port), redis_port, closed)  # no init_redis yet
    redis_capture.start()
    errors = redis_capture.total("NOSUCHCMD", "error")
    pipelines = redis_capture.total("PIPELINE", "error")
    after = _scenario(redis.Redis(port=redis_port), redis_port, closed)
    assert after == before  # same classes AND messages
    assert {step: name for step, name, _ in after} == {
        "unknown command": "ResponseError",
        "wrong type": "ResponseError",
        "pipeline error": "ResponseError",
        "connection refused": "ConnectionError",
        "plain commands": "ok",
        "blocking pop": "ok",
        "watch error": "WatchError",
    }
    assert ARG in dict((s, m) for s, _, m in after)["pipeline error"]  # the server did echo it
    redis_capture.assert_clean(*MARKERS)
    assert redis_capture.total("NOSUCHCMD", "error") == errors + 1
    assert redis_capture.total("PIPELINE", "error") == pipelines + 1


def test_async_scenario_unchanged_and_leak_free(redis_port, redis_capture):
    closed = _closed_port()
    before = asyncio.run(_ascenario(redis_port, closed))
    redis_capture.start()
    errors = redis_capture.total("NOSUCHCMD", "error")
    pipelines = redis_capture.total("PIPELINE", "error")
    after = asyncio.run(_ascenario(redis_port, closed))
    assert after == before
    assert [name for _, name, _ in after] == [
        "ResponseError",
        "ResponseError",
        "ResponseError",
        "ConnectionError",
        "ok",
        "ok",
        "WatchError",
    ]
    redis_capture.assert_clean(*MARKERS)
    assert redis_capture.total("NOSUCHCMD", "error") == errors + 1
    assert redis_capture.total("PIPELINE", "error") == pipelines + 1


def test_failure_spans_carry_type_only(redis_port, redis_capture):
    redis_capture.start()
    client = redis.Redis(port=redis_port)
    for call in (
        lambda: client.execute_command("NOSUCHCMD", f"{ARG}-1"),
        lambda: (client.lpush(f"fs:{KEY}-{RUN}", VALUE), client.get(f"fs:{KEY}-{RUN}")),
    ):
        with pytest.raises(redis.ResponseError):
            call()
    client.delete(f"fs:{KEY}-{RUN}")
    failed = [s for s in redis_capture.spans() if s.status.status_code.name == "ERROR"]
    assert failed
    for span in failed:
        assert span.events == ()
        error_type = span.attributes["error.type"]
        assert span.status.description == error_type
        assert error_type == "ResponseError"
    assert len(failed) == 2


def test_watch_error_is_ok_and_not_logged(redis_port, redis_capture):
    redis_capture.start()
    watch, pipeline = redis_capture.total("WATCH"), redis_capture.total("PIPELINE")
    key = f"watch:{KEY}-{RUN}"
    other = redis.Redis(port=redis_port)
    with redis.Redis(port=redis_port).pipeline() as pipe:
        pipe.watch(key)
        other.set(key, VALUE)
        pipe.multi()
        pipe.set(key, "x")
        with pytest.raises(redis.WatchError):
            pipe.execute()
    assert redis_capture.total("WATCH") == watch + 1
    assert redis_capture.total("PIPELINE") == pipeline + 1
    # the failure log is live (a real failure is logged) but a WatchError is not a failure
    with pytest.raises(redis.ResponseError):
        redis.Redis(port=redis_port).execute_command("NOSUCHCMD", f"{ARG}-5")
    failed = [r for r in redis_capture.records() if r.getMessage() == "redis command failed"]
    assert [r.error for r in failed] == ["ResponseError"]
    redis_capture.assert_clean(KEY, VALUE, ARG)


def test_blocking_command_is_never_slow(redis_port, redis_capture):
    redis_capture.start()  # slow_ms=0: every non-blocking command is slow
    blpop = redis_capture.total("BLPOP")
    client = redis.Redis(port=redis_port)
    assert client.blpop(f"q:{QUEUE}-{RUN}", timeout=1) is None
    assert redis_capture.total("BLPOP") == blpop + 1
    client.get(f"q:{RUN}")  # the slow log is live: this one is logged, the blocking pop is not
    slow = [
        r.redis_command for r in redis_capture.records() if r.getMessage() == "redis command slow"
    ]
    assert slow == ["GET"]
    redis_capture.assert_clean(QUEUE)


def test_failed_and_slow_logs_are_emitted_without_secrets(redis_port, redis_capture):
    redis_capture.start()
    client = redis.Redis(port=redis_port)
    client.get(f"fl:{KEY}-{RUN}")
    with pytest.raises(redis.ResponseError):
        client.execute_command("NOSUCHCMD", f"{ARG}-9")
    slow = [r for r in redis_capture.records() if r.getMessage() == "redis command slow"]
    failed = [r for r in redis_capture.records() if r.getMessage() == "redis command failed"]
    assert [r.redis_command for r in slow] == ["GET"]
    assert isinstance(slow[0].duration_ms, float)
    assert [(r.redis_command, r.error) for r in failed] == [("NOSUCHCMD", "ResponseError")]
    assert isinstance(failed[0].duration_ms, float)
    for record in slow + failed:
        assert not [m for m in (ARG, KEY) if m in repr(vars(record))]
    redis_capture.assert_clean(ARG, KEY)


def test_refused_connection_with_the_default_client_is_unchanged(redis_capture):
    closed = _closed_port()  # no retry override: the default client is what users run

    def refused() -> tuple[str, str]:
        try:
            redis.Redis(port=closed, socket_connect_timeout=1).get(f"k:{DOWN}")
        except Exception as exc:
            return type(exc).__name__, str(exc)
        return "ok", ""

    before = refused()
    redis_capture.start()
    after = refused()
    assert after == before
    assert before[0] == "ConnectionError"
    assert redis_capture.total("GET", "error") >= 1
    redis_capture.assert_clean(DOWN)


def test_key_prefix_recorded_for_plain_keys_only(redis_port, redis_capture):
    redis_capture.start()
    client = redis.Redis(port=redis_port)
    client.set(f"lst:zebra-{RUN}", VALUE)
    client.set(f"x y:{RUN}", VALUE)
    assert [s.attributes.get("redis.key_prefix") for s in redis_capture.spans()] == ["lst", None]
    from prometheus_client import generate_latest

    assert "redis.key_prefix" not in generate_latest().decode()
    redis_capture.assert_clean(VALUE, "zebra")


def test_pubsub_round_trip_still_delivers(redis_port, redis_capture):
    redis_capture.start()
    publish = redis_capture.total("PUBLISH")
    channel = f"chan:{KEY}-{RUN}"
    client = redis.Redis(port=redis_port)
    pubsub = client.pubsub()
    pubsub.subscribe(channel)
    assert pubsub.get_message(timeout=2)["type"] == "subscribe"
    client.publish(channel, VALUE)
    message = pubsub.get_message(timeout=2)
    pubsub.close()
    assert message is not None and message["data"] == VALUE.encode()
    assert redis_capture.total("PUBLISH") == publish + 1


WRONG_PASSWORD = "wrongpw" + "-333"


def test_wrong_and_missing_password_record_type_only(redis_auth_port, redis_capture):
    redis_capture.start()
    for password in (WRONG_PASSWORD, None):
        client = redis.Redis(
            port=redis_auth_port, password=password, socket_connect_timeout=2, retry=_no_retry()
        )
        with pytest.raises(redis.AuthenticationError):
            client.get(f"k:{KEY}")
    redis_capture.assert_clean(WRONG_PASSWORD, KEY, REDIS_AUTH_PASSWORD)
    spans = redis_capture.spans()
    assert spans
    assert all(s.attributes["error.type"] == "AuthenticationError" for s in spans)


def test_async_wrong_password_records_type_only(redis_auth_port, redis_capture):
    async def run() -> None:
        client = redis.asyncio.Redis(
            port=redis_auth_port,
            password=WRONG_PASSWORD,
            socket_connect_timeout=2,
            retry=_no_retry_async(),
        )
        try:
            with pytest.raises(redis.AuthenticationError):
                await client.get(f"k:{KEY}")
        finally:
            await client.aclose()

    redis_capture.start()
    asyncio.run(run())
    redis_capture.assert_clean(WRONG_PASSWORD, KEY, REDIS_AUTH_PASSWORD)
    assert redis_capture.spans()


def test_right_password_works_and_auth_never_gets_a_prefix(redis_auth_port, redis_capture):
    redis_capture.start()
    client = redis.Redis(port=redis_auth_port, password=REDIS_AUTH_PASSWORD)
    assert client.set(f"auth:{RUN}", "v") and client.get(f"auth:{RUN}") == b"v"
    redis_capture.assert_clean(REDIS_AUTH_PASSWORD)
    for span in redis_capture.spans():
        if span.name in {"AUTH", "HELLO"}:
            assert "redis.key_prefix" not in span.attributes


def _cache(port: int, **options: Any) -> dict[str, Any]:
    return {
        "default": {
            "BACKEND": "django.core.cache.backends.redis.RedisCache",
            "LOCATION": f"redis://127.0.0.1:{port}",
            **options,
        }
    }


def test_default_cache_records_documented_prefix_only(redis_port, redis_capture):
    redis_capture.start()
    with override_settings(CACHES=_cache(redis_port)):
        cache = caches["default"]
        cache.set(f"user-8472:cart-{RUN}", VALUE)
        assert cache.get(f"user-8472:cart-{RUN}") == VALUE
        cache.get_many(["a:1", "b:2"])
        cache.delete_many(["a:1"])
        cache.delete(f"user-8472:cart-{RUN}")
    redis_capture.assert_clean(VALUE, "cart")
    prefixes = {s.attributes.get("redis.key_prefix") for s in redis_capture.spans()}
    assert "user-8472" in prefixes  # docs/redis.md "Key prefix": digits are recorded
    assert redis_capture.total("MGET") >= 1 and redis_capture.total("DEL") >= 1


def test_cache_key_prefix_setting_hides_the_application_key(redis_port, redis_capture):
    redis_capture.start()
    with override_settings(CACHES=_cache(redis_port, KEY_PREFIX="tenantx")):
        cache = caches["default"]
        cache.set(f"user-8472:cart-{RUN}", VALUE)
        assert cache.get(f"user-8472:cart-{RUN}") == VALUE
        cache.delete(f"user-8472:cart-{RUN}")
    assert {s.attributes.get("redis.key_prefix") for s in redis_capture.spans()} == {"tenantx"}
    redis_capture.assert_clean("user-8472", "cart", VALUE)


def test_cache_key_prefix_off_by_default(redis_port, redis_capture):
    redis_capture.start(key_prefix=False)
    with override_settings(CACHES=_cache(redis_port, KEY_PREFIX="tenantx")):
        cache = caches["default"]
        cache.set(f"user-8472:cart-{RUN}", VALUE)
        cache.delete(f"user-8472:cart-{RUN}")
    assert redis_capture.spans()
    assert all("redis.key_prefix" not in s.attributes for s in redis_capture.spans())
    redis_capture.assert_clean("tenantx", "user-8472", VALUE)


def test_cache_failure_raises_the_same_exception(redis_capture):
    closed = _closed_port()
    key = f"k:{KEY}"

    def failure() -> tuple[str, str]:
        with override_settings(CACHES=_cache(closed)):
            try:
                caches["default"].get(key)
            except Exception as exc:
                return type(exc).__name__, str(exc)
        return "ok", ""

    before = failure()
    redis_capture.start()
    after = failure()
    assert after == before
    assert before[0] == "ConnectionError"
    redis_capture.assert_clean(KEY)


# A child process, because trace.set_tracer_provider() works once per process and other
# integration tests set it. init_redis() first, the provider later, as docs/redis.md shows.
_CHILD = """
import sys
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import ConsoleSpanExporter, SimpleSpanProcessor
from observe_kit.redis_integration import init_redis
init_redis()
provider = TracerProvider()
provider.add_span_processor(SimpleSpanProcessor(ConsoleSpanExporter()))
trace.set_tracer_provider(provider)
import redis
c = redis.Redis(port=int(sys.argv[1]))
c.set("k:" + sys.argv[2], sys.argv[3])
try:
    c.execute_command("NOSUCHCMD", sys.argv[4])
except redis.ResponseError:
    pass
"""


def test_global_provider_set_after_init_receives_spans(redis_port):
    child_markers = ("secretval-1", "secretval-2", "secretarg-3")
    out = subprocess.run(
        [sys.executable, "-I", "-c", _CHILD, str(redis_port), *child_markers],
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    )
    output = out.stdout + out.stderr
    assert '"name": "SET"' in out.stdout and '"name": "NOSUCHCMD"' in out.stdout
    assert not [m for m in child_markers if m in output]
