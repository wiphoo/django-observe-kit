import sys

import fakeredis
import pytest
import redis
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import StatusCode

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
