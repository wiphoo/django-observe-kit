import asyncio
import importlib
import logging
from types import SimpleNamespace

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


async def _aclose(client):
    close = getattr(client, "aclose", None) or client.close  # aclose: redis-py 5.0.1+
    await close()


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
        await _aclose(client)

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


def _provider():
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    return provider, exporter


def test_async_failed_command(caplog):
    from opentelemetry.trace import StatusCode

    provider, exporter = _provider()
    init_redis(tracer_provider=provider)
    before = _total("GET", "error")

    async def run():
        server = fakeredis.FakeServer()
        server.connected = False
        with pytest.raises(redis.ConnectionError):
            await fakeredis.FakeAsyncRedis(server=server).get("k:tok123")

    asyncio.run(run())
    assert _total("GET", "error") == before + 1
    (span,) = exporter.get_finished_spans()
    assert span.status.status_code == StatusCode.ERROR
    assert span.status.description == "ConnectionError"
    assert span.events == ()
    assert "tok123" not in span.to_json()
    (record,) = _records(caplog)
    assert (record.getMessage(), record.error) == ("redis command failed", "ConnectionError")


def test_async_pipeline_counts_once():
    init_redis()
    pipelines, sets = _total("PIPELINE", "ok"), _total("SET", "ok")

    async def run():
        client = fakeredis.FakeAsyncRedis()
        async with client.pipeline() as pipe:
            pipe.set("a", "1")
            pipe.set("b", "2")
            await pipe.execute()
        await _aclose(client)

    asyncio.run(run())
    assert _total("PIPELINE", "ok") == pipelines + 1
    assert _total("SET", "ok") == sets


def test_cancelled_command_records_nothing(caplog):
    init_redis(slow_ms=0)
    ok, error, timed = _total("BLPOP", "ok"), _total("BLPOP", "error"), _timed("BLPOP")

    async def run():
        task = asyncio.ensure_future(fakeredis.FakeAsyncRedis().blpop("q", timeout=5))
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(run())
    assert (_total("BLPOP", "ok"), _total("BLPOP", "error"), _timed("BLPOP")) == (ok, error, timed)
    assert _records(caplog) == []


@pytest.mark.parametrize(
    "command",
    [
        ("AUTH", "session:secret"),
        ("HELLO", "3", "AUTH", "session:user", "session:secret"),
        ("CONFIG", "GET", "session:x"),
        ("EVAL", "session:x", "1", "session:abc"),
    ],
    ids=lambda command: command[0],
)
def test_key_prefix_never_recorded_for_non_key_commands(caplog, command):
    provider, exporter = _provider()
    init_redis(slow_ms=0, key_prefix=True, tracer_provider=provider)
    try:
        fakeredis.FakeRedis().execute_command(*command)
    except redis.RedisError:
        pass  # failed or slow: either way a log line is written
    (span,) = exporter.get_finished_spans()
    assert "redis.key_prefix" not in span.attributes
    records = _records(caplog)
    assert records
    assert all(not hasattr(record, "key_prefix") for record in records)
    assert "session" not in span.to_json() + str([r.__dict__ for r in records])


def test_cluster_targets_are_wrapped():
    cluster = pytest.importorskip("redis.cluster")
    init_redis()
    for owner, method in [
        (cluster.RedisCluster, "execute_command"),
        (cluster.ClusterPipeline, "execute"),
    ]:
        assert (owner, method) in integration._wrapped
        assert hasattr(vars(owner)[method], "__wrapped__")


def test_key_prefix_skipped_for_combined_command_string(caplog):
    provider, exporter = _provider()
    init_redis(slow_ms=0, key_prefix=True, tracer_provider=provider)
    client = fakeredis.FakeRedis()
    client.execute_command("SET session:abc", "credential:verysecret")  # args[1] is a value
    client.set("session:abc", "v")
    combined, normal = exporter.get_finished_spans()
    combined_log, normal_log = _records(caplog)
    assert "redis.key_prefix" not in combined.attributes
    assert not hasattr(combined_log, "key_prefix")
    assert "credential" not in combined.to_json() + str(combined_log.__dict__)
    assert normal.attributes["redis.key_prefix"] == "session"
    assert normal_log.key_prefix == "session"


def test_plain_clients_give_no_warning(caplog):
    init_redis()
    for _ in range(3):
        fakeredis.FakeRedis().get("k")
    assert _records(caplog) == []


def _transaction_strategy(module, send):
    """A cluster transaction pipeline without a server: ``send`` answers each command.

    Covers the slot lookups of redis-py 6.2 to 8.2 (``_pipe.determine_slot``,
    ``_resolve_transaction_slot``, ``cluster_client._determine_slot``).
    """
    if not hasattr(module, "TransactionStrategy"):
        pytest.skip("this redis-py has no cluster transactions")  # added in redis-py 6.2
    strategy = object.__new__(module.TransactionStrategy)
    strategy._watching = False
    strategy._explicit_transaction = False
    strategy._pipeline_slots = set()
    strategy._retrying = None
    if module.__name__ == "redis.cluster":
        strategy._resolve_transaction_slot = lambda *args: 1
        strategy._pipe = SimpleNamespace(determine_slot=lambda *args: 1)
        strategy._retry = SimpleNamespace(call_with_retry=lambda do, *a, **k: do())
    else:

        async def resolve(*args):
            return 1

        async def call_with_retry(do, *args, **kwargs):
            return await do()

        strategy._resolve_transaction_slot = resolve
        strategy._retry = SimpleNamespace(call_with_retry=call_with_retry)
        strategy._pipe = SimpleNamespace(
            cluster_client=SimpleNamespace(
                _initialize=False,
                _determine_slot=resolve,
                commands_parser=SimpleNamespace(node=None),
            )
        )
    strategy._get_connection_and_send_command = send
    return strategy


@pytest.mark.parametrize("module_name", ["redis.cluster", "redis.asyncio.cluster"])
def test_cluster_transaction_watch_is_recorded(caplog, module_name):
    """WATCH and the commands run while watching go through TransactionStrategy's own path."""
    module = importlib.import_module(module_name)
    is_async = module_name != "redis.cluster"
    provider, exporter = _provider()
    init_redis(slow_ms=10_000, tracer_provider=provider)
    before = {(c, s): _total(c, s) for c, s in [("WATCH", "ok"), ("GET", "ok"), ("LPUSH", "error")]}

    def answer(*args, **options):
        if args[0] == "LPUSH":
            raise redis.ResponseError("WRONGTYPE k:tok123 holds the wrong kind of value")
        return "v"

    async def async_answer(*args, **options):
        return answer(*args, **options)

    strategy = _transaction_strategy(module, async_answer if is_async else answer)

    async def run_async():
        for command in ("WATCH", "GET"):
            await strategy.execute_command(command, "k:tok123")
        with pytest.raises(redis.ResponseError):
            await strategy.execute_command("LPUSH", "k:tok123", "v")

    if is_async:
        asyncio.run(run_async())
    else:
        for command in ("WATCH", "GET"):
            strategy.execute_command(command, "k:tok123")
        with pytest.raises(redis.ResponseError):
            strategy.execute_command("LPUSH", "k:tok123", "v")

    for (command, status), count in before.items():
        assert _total(command, status) == count + 1
    spans = exporter.get_finished_spans()
    assert [span.name for span in spans] == ["WATCH", "GET", "LPUSH"]
    assert spans[2].status.description == "ResponseError"
    assert spans[2].events == ()
    assert all(span.attributes["db.system"] == "redis" for span in spans)
    (failed,) = [r for r in _records(caplog) if r.levelno == logging.ERROR]
    assert failed.error == "ResponseError"
    text = "".join(span.to_json() for span in spans) + str(failed.__dict__)
    assert "tok123" not in text and "WRONGTYPE" not in text


@pytest.mark.parametrize("module_name", ["redis.cluster", "redis.asyncio.cluster"])
def test_redirected_cluster_pipeline_counts_once(monkeypatch, caplog, module_name):
    """On MOVED/ASK, redis-py runs each queued command again through the cluster client's
    ``execute_command``; that retry belongs to the pipeline and is not recorded again."""
    module = importlib.import_module(module_name)
    is_async = module_name != "redis.cluster"
    client = object.__new__(module.RedisCluster)

    if is_async:

        async def command(self, *args, **kwargs):
            return "v"

        async def execute(self, *args, **kwargs):
            return [await client.execute_command("GET", f"k{i}:tok123") for i in range(3)]

    else:

        def command(self, *args, **kwargs):
            return "v"

        def execute(self, *args, **kwargs):
            return [client.execute_command("GET", f"k{i}:tok123") for i in range(3)]

    monkeypatch.setattr(module.RedisCluster, "execute_command", command)
    monkeypatch.setattr(module.ClusterPipeline, "execute", execute)
    provider, exporter = _provider()
    init_redis(slow_ms=0, tracer_provider=provider)
    pipelines, gets = _total("PIPELINE", "ok"), _total("GET", "ok")
    pipe = object.__new__(module.ClusterPipeline)
    if is_async:
        assert asyncio.run(pipe.execute()) == ["v"] * 3
    else:
        assert pipe.execute() == ["v"] * 3
    assert _total("PIPELINE", "ok") == pipelines + 1
    assert _total("GET", "ok") == gets
    assert len(exporter.get_finished_spans()) == 1
    assert [r.redis_command for r in _records(caplog)] == ["PIPELINE"]
    # Commands outside a pipeline are still recorded.
    if is_async:
        asyncio.run(client.execute_command("GET", "k"))
    else:
        client.execute_command("GET", "k")
    assert _total("GET", "ok") == gets + 1


def test_standalone_pipeline_does_not_silence_other_instrumentation():
    """Only a cluster pipeline suppresses instrumentation, for its own retries."""
    from opentelemetry.instrumentation.utils import is_instrumentation_enabled

    init_redis()
    seen = []

    def callback(response, **options):
        seen.append((is_instrumentation_enabled(), integration._in_pipeline.get()))
        return response

    client = fakeredis.FakeRedis()
    client.set_response_callback("GET", callback)
    pipe = client.pipeline()
    pipe.get("k")
    pipe.execute()
    assert seen == [(True, False)]
