import asyncio
import logging

import fakeredis
import pytest
import redis
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from prometheus_client import REGISTRY

import observe_kit.redis_integration as integration
from observe_kit.otel.config import ConfigurationError
from observe_kit.redis_integration import _reset_for_tests, init_redis
from observe_kit.redis_keys import key_prefix_enabled

LOGGER = "observe_kit.redis"


@pytest.fixture(autouse=True)
def _clean(caplog):
    _reset_for_tests()
    caplog.set_level(logging.DEBUG, logger=LOGGER)
    yield
    _reset_for_tests()


def _total(command, status):
    labels = {"command": command, "status": status}
    return REGISTRY.get_sample_value("redis_commands_total", labels) or 0.0


def _timed(command):
    labels = {"command": command}
    return REGISTRY.get_sample_value("redis_command_duration_seconds_count", labels) or 0.0


def _records(caplog):
    return [r for r in caplog.records if r.name == LOGGER]


def _down():
    server = fakeredis.FakeServer()
    server.connected = False
    return fakeredis.FakeRedis(server=server)


def test_counts_and_times(caplog):
    init_redis()
    ok, timed = _total("GET", "ok"), _timed("GET")
    fakeredis.FakeRedis().get("k")
    assert _total("GET", "ok") == ok + 1
    assert _timed("GET") == timed + 1
    assert _records(caplog) == []


def test_pipeline_counts_once():
    init_redis()
    pipelines, sets = _total("PIPELINE", "ok"), _total("SET", "ok")
    pipe = fakeredis.FakeRedis().pipeline()
    pipe.set("a", "1")
    pipe.set("b", "2")
    pipe.execute()
    assert _total("PIPELINE", "ok") == pipelines + 1
    assert _total("SET", "ok") == sets


def test_async_command():
    init_redis()
    before = _total("GET", "ok")

    async def run():
        client = fakeredis.FakeAsyncRedis()
        await client.get("k")
        await client.aclose()

    asyncio.run(run())
    assert _total("GET", "ok") == before + 1


def test_slow_log(caplog):
    init_redis(slow_ms=0)
    fakeredis.FakeRedis().get("k")
    (record,) = _records(caplog)
    assert record.getMessage() == "redis command slow"
    assert record.levelno == logging.WARNING
    assert record.redis_command == "GET"
    assert not hasattr(record, "key_prefix")


def test_failure_log_has_type_only(caplog):
    init_redis()
    with pytest.raises(redis.ConnectionError):
        _down().get("k:tok123")
    (record,) = _records(caplog)
    assert record.getMessage() == "redis command failed"
    assert record.levelno == logging.ERROR
    assert record.error == "ConnectionError"
    assert record.exc_info is None
    assert "tok123" not in str(record.__dict__)


def test_failure_log_rate_limited(caplog):
    init_redis()
    before = _total("GET", "error")
    client = _down()
    for _ in range(5):
        with pytest.raises(redis.ConnectionError):
            client.get("k")
    assert _total("GET", "error") == before + 5
    assert len(_records(caplog)) == 1


@pytest.mark.parametrize(
    "blocking",
    [
        lambda client: client.blpop("q", timeout=0.01),
        lambda client: client.xread({"s": "0"}, block=10),
    ],
    ids=["BLPOP", "XREAD"],
)
def test_blocking_command_not_slow(caplog, blocking):
    init_redis(slow_ms=0)
    client = fakeredis.FakeRedis()
    blocking(client)
    client.get("k")
    (record,) = _records(caplog)
    assert record.redis_command == "GET"


def test_wrap_failure_midway_leaves_nothing_wrapped(monkeypatch):
    import wrapt

    real = wrapt.wrap_function_wrapper
    calls = []

    def flaky(*args, **kwargs):
        calls.append(args)
        if len(calls) == 3:
            raise RuntimeError("wrap failed")
        return real(*args, **kwargs)

    monkeypatch.setattr(wrapt, "wrap_function_wrapper", flaky)
    with pytest.raises(RuntimeError):
        init_redis()
    assert integration._wrapped == []
    assert not hasattr(redis.Redis.execute_command, "__wrapped__")
    monkeypatch.setattr(wrapt, "wrap_function_wrapper", real)
    init_redis()
    before = _total("GET", "ok")
    fakeredis.FakeRedis().get("k")
    assert _total("GET", "ok") == before + 1


def test_watch_error_is_ok(caplog):
    init_redis()
    ok, error = _total("PIPELINE", "ok"), _total("PIPELINE", "error")
    server = fakeredis.FakeServer()
    client = fakeredis.FakeRedis(server=server)
    other = fakeredis.FakeRedis(server=server)
    client.set("k", "1")
    with client.pipeline() as pipe:
        pipe.watch("k")
        other.set("k", "2")
        pipe.multi()
        pipe.set("k", "3")
        with pytest.raises(redis.WatchError):
            pipe.execute()
    assert _total("PIPELINE", "ok") == ok + 1
    assert _total("PIPELINE", "error") == error
    assert _records(caplog) == []


def test_key_prefix_opt_in(caplog):
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    init_redis(slow_ms=0, key_prefix=True, tracer_provider=provider)
    fakeredis.FakeRedis().get("session:tok123")
    (record,) = _records(caplog)
    assert record.key_prefix == "session"
    (span,) = exporter.get_finished_spans()
    assert span.attributes["redis.key_prefix"] == "session"
    assert "tok123" not in str(record.__dict__)


def test_bookkeeping_failure_does_not_break_call(monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(integration, "observe_redis", boom)
    init_redis(slow_ms=0)
    client = fakeredis.FakeRedis()
    client.set("k", "v")
    assert client.get("k") == b"v"


def test_negative_slow_ms_rejected():
    with pytest.raises(ConfigurationError, match="slow_ms"):
        init_redis(slow_ms=-1)


def test_key_prefix_flag_set_and_reset():
    init_redis(key_prefix=True)
    assert key_prefix_enabled()
    _reset_for_tests()
    assert not key_prefix_enabled()
