import logging
import sys

import fakeredis
import pytest
import redis
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import StatusCode
from prometheus_client import REGISTRY

from observe_kit.otel.config import ConfigurationError
from observe_kit.otel.safe_tracer import DROP
from observe_kit.redis_integration import _reset_for_tests, _rewrite, init_redis


@pytest.fixture(autouse=True)
def _clean():
    _reset_for_tests()
    yield
    _reset_for_tests()


@pytest.fixture
def exporter():
    return InMemorySpanExporter()


@pytest.fixture
def provider(exporter):
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    return provider


def _failing_get():
    server = fakeredis.FakeServer()
    server.connected = False
    with pytest.raises(redis.ConnectionError):
        fakeredis.FakeRedis(server=server).get("k:tok123")


def _assert_type_only(exporter):
    (span,) = exporter.get_finished_spans()
    assert span.status.status_code == StatusCode.ERROR
    assert span.status.description == "ConnectionError"
    assert span.events == ()
    assert span.attributes["error.type"] == "ConnectionError"
    assert "tok123" not in span.to_json()


def test_command_span_hides_arguments(provider, exporter):
    init_redis(tracer_provider=provider)
    fakeredis.FakeRedis().set("session:tok123", "secret")
    (span,) = exporter.get_finished_spans()
    assert span.name == "SET"
    text = span.to_json()
    assert "tok123" not in text and "secret" not in text


def test_failed_command_records_type_only(provider, exporter):
    init_redis(tracer_provider=provider)
    _failing_get()
    _assert_type_only(exporter)


def test_newline_in_command_string_records_command_only(provider, exporter):
    init_redis(tracer_provider=provider)
    client = fakeredis.FakeRedis()
    with pytest.raises(redis.ResponseError):
        client.execute_command("SET user\nsmith v")
    pipe = client.pipeline(transaction=False)
    pipe.execute_command("SET a\nsmith", "v")
    pipe.get("a")
    pipe.execute(raise_on_error=False)
    single, pipeline = exporter.get_finished_spans()
    assert (single.name, single.attributes["db.statement"]) == ("SET", "SET ?\n? ?")
    assert pipeline.attributes["db.statement"] == "SET ?\n? ?\nGET ?"
    assert "smith" not in (single.to_json() + pipeline.to_json()).lower()


def test_combined_command_string_records_command_only(provider, exporter):
    init_redis(tracer_provider=provider)
    before = REGISTRY.get_sample_value("redis_commands_total", {"command": "SET", "status": "ok"})
    fakeredis.FakeRedis().execute_command("SET usersmith v")
    (span,) = exporter.get_finished_spans()
    assert span.name == "SET"
    assert span.attributes["db.statement"] == "SET ? ?"
    assert "usersmith" not in span.to_json().lower()
    after = REGISTRY.get_sample_value("redis_commands_total", {"command": "SET", "status": "ok"})
    assert after == (before or 0.0) + 1


@pytest.mark.parametrize(
    ("key", "value", "expected"),
    [
        ("span.name", "SET usersmith v", "SET"),
        ("span.name", "CONFIG GET", "CONFIG GET"),
        ("span.name", "redis.search", "redis.search"),
        ("db.statement", "SET usersmith v", "SET ? ?"),
        ("db.statement", "CONFIG GET ?", "CONFIG GET ?"),
        ("db.query.text", "SET a b ?\nGET ?", "SET ? ? ?\nGET ?"),
        ("db.statement", "", ""),
        ("db.statement", "SET user\nsmith v", "SET ?\n? ?"),
        ("db.statement", "SET a\nsmith ?\nGET ?", "SET ?\n? ?\nGET ?"),
        ("db.statement", "OBJECT ? ?", "OBJECT ? ?"),
        (
            "db.statement",
            "SET ? ?\nZUNIONSTORE ? ?\nlcs ? ?\njson.set ? ?\nJANE.DOE ?\nJSON.x-1 ?",
            "SET ? ?\nZUNIONSTORE ? ?\nLCS ? ?\nJSON.SET ? ?\n? ?\n? ?",
        ),
        ("db.statement", "GET ?\nconfig get ?", "GET ?\nCONFIG GET ?"),
        ("db.statement", "SET user\nJSON.JANESMITH v", "SET ?\n? ?"),
    ],
)
def test_rewrite_keeps_command_words_only(key, value, expected):
    assert _rewrite(key, value) == expected


def test_search_attributes_dropped():
    assert _rewrite("redis.search.query", "x") is DROP
    assert _rewrite("redis.create_index.fields", "x") is DROP
    assert _rewrite("db.statement", "GET") == "GET"


def test_replaces_existing_instrumentation(provider, exporter):
    from opentelemetry.instrumentation.redis import RedisInstrumentor

    RedisInstrumentor().instrument()
    init_redis(tracer_provider=provider)
    _failing_get()
    _assert_type_only(exporter)


def test_second_call_is_noop(provider, exporter):
    init_redis(tracer_provider=provider)
    init_redis(tracer_provider=provider)
    fakeredis.FakeRedis().get("k")
    assert len(exporter.get_finished_spans()) == 1


def test_missing_extra(monkeypatch):
    monkeypatch.setitem(sys.modules, "redis", None)
    with pytest.raises(ConfigurationError, match=r"django-observe-kit\[redis\]"):
        init_redis()


_PATCHED = ("execute_command", "execute", "immediate_execute_command", "pipeline")
_MISSING = object()


@pytest.fixture
def restore_redis_classes():
    """Undo the Redis patches made by the test, so later tests see the classes as before."""
    import importlib

    saved = []
    for module in (
        "redis.client",
        "redis.cluster",
        "redis.asyncio.client",
        "redis.asyncio.cluster",
    ):
        for cls in vars(importlib.import_module(module)).values():
            if isinstance(cls, type) and cls.__module__.startswith("redis"):
                saved += [(cls, n, cls.__dict__.get(n, _MISSING)) for n in _PATCHED]
    yield
    _reset_for_tests()
    for cls, name, value in saved:
        if value is _MISSING:
            if name in cls.__dict__:
                delattr(cls, name)
        else:
            setattr(cls, name, value)


def test_replaces_instrumentation_behind_sentry_patch(provider, exporter, restore_redis_classes):
    from opentelemetry.instrumentation.redis import RedisInstrumentor
    from sentry_sdk.integrations.redis import RedisIntegration

    RedisInstrumentor().instrument(tracer_provider=provider)  # e.g. opentelemetry-instrument
    # What init_sentry() does to Redis: patch it by plain assignment, on top of OpenTelemetry.
    # Called directly, because a full init_sentry() installs process-wide integrations
    # that other tests do not expect.
    RedisIntegration.setup_once()
    assert not hasattr(redis.Redis.execute_command, "__wrapped__")
    init_redis(tracer_provider=provider)
    _failing_get()
    _assert_type_only(exporter)


def test_strip_does_not_touch_other_objects(restore_redis_classes):
    touched = []

    class Lazy:
        def __getattr__(self, name):
            touched.append(name)
            raise RuntimeError("evaluated")

    lazy = Lazy()
    original = redis.Redis.execute_command

    def patched(self, *args, **kwargs):
        assert lazy is not None
        return original(self, *args, **kwargs)

    redis.Redis.execute_command = patched
    init_redis()
    fakeredis.FakeRedis().set("k", "v")
    assert touched == []


def test_strips_instrumentation_under_another_wrapt_wrapper(
    provider, exporter, restore_redis_classes
):
    import wrapt
    from opentelemetry.instrumentation.redis import RedisInstrumentor
    from sentry_sdk.integrations.redis import RedisIntegration

    calls = []

    def app_wrapper(wrapped, instance, args, kwargs):
        calls.append(args[0])
        return wrapped(*args, **kwargs)

    RedisInstrumentor().instrument(tracer_provider=provider)
    wrapt.wrap_function_wrapper(redis.Redis, "execute_command", app_wrapper)
    RedisIntegration.setup_once()  # plain patch on top: the app wrapper sits in between
    init_redis(tracer_provider=provider)
    _failing_get()
    _assert_type_only(exporter)
    assert calls == ["GET"]


def test_splice_works_with_pure_python_wrapt(tmp_path):
    """Re-run the splice tests with wrapt's C extension off (PyPy, platforms without wheels)."""
    import os
    import subprocess
    import xml.etree.ElementTree as ET

    tests = [
        test_replaces_instrumentation_behind_sentry_patch.__name__,
        test_strips_instrumentation_under_another_wrapt_wrapper.__name__,
    ]
    report = tmp_path / "report.xml"
    code = (
        "import sys, wrapt, pytest\n"
        "assert 'wrapt._wrappers' not in sys.modules, 'wrapt C extension still loaded'\n"
        "sys.exit(pytest.main(sys.argv[1:]))\n"
    )
    args = [f"{__file__}::{name}" for name in tests]
    args += ["-q", "-p", "no:cacheprovider", "--no-cov", f"--junitxml={report}"]
    env = {**os.environ, "WRAPT_DISABLE_EXTENSIONS": "1"}
    result = subprocess.run(
        [sys.executable, "-c", code, *args], env=env, capture_output=True, text=True
    )
    assert result.returncode == 0, result.stdout[-3000:] + result.stderr[-3000:]
    cases = ET.parse(report).getroot().iter("testcase")
    passed = {case.get("name") for case in cases if len(case) == 0}  # no failure/skip child
    assert passed == set(tests)


def _unknown_command(client):
    with pytest.raises(redis.ResponseError):
        client.execute_command("NOSUCHCMD", "k:tok123")


def _assert_safe_spans(exporter):
    spans = exporter.get_finished_spans()
    assert spans
    for span in spans:
        assert span.events == ()
        assert span.status.description in (None, "ResponseError", "ConnectionError")
        assert "tok123" not in span.to_json()


def _instrument_client(client, provider=None):
    from opentelemetry.instrumentation.redis import RedisInstrumentor

    RedisInstrumentor().instrument_client(client, tracer_provider=provider)


def _state():
    """What init_redis changes: compared before and after a refused start."""
    from opentelemetry.instrumentation.redis import RedisInstrumentor

    from observe_kit import redis_integration
    from observe_kit.redis_keys import key_prefix_enabled

    return (
        vars(redis.Redis)["execute_command"],
        vars(RedisInstrumentor)["instrument_client"],
        RedisInstrumentor().is_instrumented_by_opentelemetry,
        list(redis_integration._wrapped),
        redis_integration._initialized,
        key_prefix_enabled(),
    )


def test_client_instrumented_before_init_stops_startup(provider, exporter):
    import gc

    from opentelemetry.instrumentation.redis import RedisInstrumentor

    RedisInstrumentor().instrument(tracer_provider=provider)  # replaced later, not now
    client = fakeredis.FakeRedis()
    _instrument_client(client, provider)
    attrs = dict(vars(client))
    before = _state()
    with pytest.raises(ConfigurationError) as error:
        init_redis(key_prefix=True, tracer_provider=provider)
    message = str(error.value)
    assert "instrument_client()" in message
    assert "FakeRedis" not in message and "0x" not in message
    assert _state() == before  # nothing half done
    assert vars(client) == attrs  # the client is not modified
    # uninstrument_client() leaves the instrument() layer bound on the client.
    RedisInstrumentor().uninstrument_client(client)
    with pytest.raises(ConfigurationError):
        init_redis(tracer_provider=provider)
    # Fixed by the application: the retry works.
    del client, error, attrs
    gc.collect()
    init_redis(tracer_provider=provider)
    exporter.clear()
    client = fakeredis.FakeRedis()
    _unknown_command(client)
    _assert_safe_spans(exporter)


def test_uninstrumented_client_does_not_stop_startup(provider, exporter):
    from opentelemetry.instrumentation.redis import RedisInstrumentor

    client = fakeredis.FakeRedis()
    _instrument_client(client, provider)
    RedisInstrumentor().uninstrument_client(client)
    assert vars(client)["_is_instrumented_by_opentelemetry"]  # the flag stays set
    init_redis(tracer_provider=provider)
    _unknown_command(client)
    # uninstrument_client() put back the methods from before init_redis: documented.
    assert exporter.get_finished_spans() == ()


def test_dropped_instrumented_client_does_not_stop_startup():
    import gc

    client = fakeredis.FakeRedis()
    _instrument_client(client)
    del client
    gc.collect()
    init_redis()


@pytest.mark.parametrize(
    "module", ["redis", "redis.asyncio", "redis.cluster", "redis.asyncio.cluster"]
)
def test_every_client_kind_is_checked(module):
    """No server needed: a bare client object, instrumented the way instrument_client does."""
    import importlib

    cls = importlib.import_module(module).RedisCluster if "cluster" in module else None
    cls = cls or importlib.import_module(module).Redis
    client = object.__new__(cls)
    _instrument_client(client)
    with pytest.raises(ConfigurationError):
        init_redis()


def test_wrapper_on_top_of_client_instrumentation_still_stops_startup():
    import functools

    client = fakeredis.FakeRedis()
    _instrument_client(client)
    client.execute_command = functools.partial(client.execute_command)
    with pytest.raises(ConfigurationError):
        init_redis()


def test_application_override_is_kept():
    import types

    client = fakeredis.FakeRedis()
    original = client.execute_command

    def prefixed(self, command, key, *rest, **kwargs):
        return original(command, f"tenant1:{key}", *rest, **kwargs)

    client.execute_command = types.MethodType(prefixed, client)
    init_redis()
    client.set("k", "v")
    assert original("GET", "tenant1:k") == b"v"


class _UnhashableMeta(type):
    def __eq__(cls, other):  # no __hash__: the class cannot be a dict key
        return cls is other


class _Unhashable(metaclass=_UnhashableMeta):
    pass


def test_odd_object_does_not_switch_the_check_off(caplog):
    odd = _Unhashable()
    client = fakeredis.FakeRedis()
    _instrument_client(client)
    with pytest.raises(ConfigurationError):
        init_redis()
    del client
    import gc

    gc.collect()
    init_redis()  # the odd object alone: started, and the gap is reported
    (message,) = _warnings(caplog)
    assert "1 object" in message and "TypeError" in message
    assert odd is not None


def test_failed_check_logs_a_warning(monkeypatch, caplog):
    import gc

    def broken():
        raise RuntimeError("detail")

    monkeypatch.setattr(gc, "get_objects", broken)
    init_redis()
    (message,) = _warnings(caplog)
    assert "RuntimeError" in message and "detail" not in message
    assert "instrument_client" in message


def _warnings(caplog):
    return [
        r.getMessage()
        for r in caplog.records
        if r.name == "observe_kit.redis" and r.levelno == logging.WARNING
    ]


def test_instrument_client_after_init_does_nothing(provider, exporter, caplog):
    from opentelemetry.instrumentation.redis import RedisInstrumentor

    init_redis(tracer_provider=provider)
    client = fakeredis.FakeRedis()
    RedisInstrumentor().instrument_client(client, tracer_provider=provider)
    RedisInstrumentor.instrument_client(client)
    assert "execute_command" not in vars(client)
    assert len(_warnings(caplog)) == 2
    assert all("tok123" not in m and "FakeRedis" not in m for m in _warnings(caplog))
    _unknown_command(client)
    _assert_safe_spans(exporter)


def test_reset_restores_instrument_client():
    from opentelemetry.instrumentation.redis import RedisInstrumentor

    original = vars(RedisInstrumentor)["instrument_client"]
    init_redis()
    assert vars(RedisInstrumentor)["instrument_client"] is not original
    _reset_for_tests()
    assert vars(RedisInstrumentor)["instrument_client"] is original
    client = fakeredis.FakeRedis()
    RedisInstrumentor().instrument_client(client)
    assert "execute_command" in vars(client)
    RedisInstrumentor().uninstrument_client(client)
