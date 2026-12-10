import sqlite3
import sys
from collections.abc import Iterator
from types import ModuleType
from typing import Any

import pytest
from opentelemetry.instrumentation.dbapi import instrument_connection
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from observe_kit import postgres_integration
from observe_kit.otel.config import ConfigurationError
from observe_kit.otel.safe_tracer import DROP, SafeTracerProvider
from observe_kit.postgres_integration import _rewrite, init_postgres


@pytest.fixture(autouse=True)
def _reset() -> Iterator[None]:
    postgres_integration._reset_for_tests()
    yield
    postgres_integration._reset_for_tests()


def _traced() -> tuple[Any, InMemorySpanExporter]:
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    connection = instrument_connection(
        "t",
        sqlite3.connect(":memory:"),
        "postgresql",
        tracer_provider=SafeTracerProvider(provider, _rewrite),
    )
    return connection.cursor(), exporter


def _only_span(exporter: InMemorySpanExporter) -> ReadableSpan:
    (span,) = exporter.get_finished_spans()
    return span


def test_query_span_hides_values() -> None:
    cursor, exporter = _traced()
    assert cursor.execute("SELECT 'jane@x.com'").fetchall() == [("jane@x.com",)]
    span = _only_span(exporter)
    assert span.name == "SELECT"
    assert (span.attributes or {})["db.statement"] == "SELECT ?"
    assert "jane" not in span.to_json()


@pytest.mark.parametrize(
    "sql,name", [("--jane@x.com\nSELECT 1", "postgresql"), ("SELECT'jane@x.com'", "SELECT")]
)
def test_span_name_hides_values(sql: str, name: str) -> None:
    cursor, exporter = _traced()
    cursor.execute(sql)
    span = _only_span(exporter)
    assert span.name == name
    assert "jane" not in span.to_json()


def test_error_message_not_recorded() -> None:
    cursor, exporter = _traced()
    with pytest.raises(sqlite3.OperationalError):
        cursor.execute('SELECT * FROM "jane@x.com"')
    span = _only_span(exporter)
    assert span.events == ()
    assert span.status.description == "OperationalError"


class _Composable:
    def __str__(self) -> str:
        return "SQL(\"SELECT 'jane@x.com'\")"


@pytest.mark.parametrize(
    "key,value,expected",
    [
        ("db.statement", "SELECT 'jane@x.com'", "SELECT ?"),
        ("db.query.text", "SELECT 'jane@x.com'", "SELECT ?"),
        # psycopg2 hands over the statement object as it was passed to execute().
        ("db.statement", b"SELECT 'jane@x.com'", "SELECT ?"),
        ("db.statement", _Composable(), DROP),
        ("db.statement.parameters", "('jane@x.com',)", DROP),
        ("db.system", "postgresql", "postgresql"),
        ("span.name", "SELECT", "SELECT"),
        ("span.name", "'jane@x.com'", "postgresql"),
    ],
)
def test_rewrite(key: str, value: Any, expected: Any) -> None:
    assert _rewrite(key, value) == expected


def _instrumentor(calls: list[Any], driver: str, instrumented: bool = False) -> type:
    class Fake:
        is_instrumented_by_opentelemetry = instrumented

        def instrument(self, **kwargs: Any) -> None:
            calls.append((driver, "instrument", kwargs["tracer_provider"]))

        def uninstrument(self) -> None:
            calls.append((driver, "uninstrument", None))

    return Fake


def _install(
    monkeypatch: pytest.MonkeyPatch, drivers: tuple[str, ...], instrumented: bool = False
) -> list[Any]:
    calls: list[Any] = []
    for driver, class_name in (
        ("psycopg", "PsycopgInstrumentor"),
        ("psycopg2", "Psycopg2Instrumentor"),
    ):
        # None in sys.modules makes the import raise ImportError.
        stub = ModuleType(driver) if driver in drivers else None
        monkeypatch.setitem(sys.modules, driver, stub)
        module = ModuleType(f"opentelemetry.instrumentation.{driver}")
        setattr(module, class_name, _instrumentor(calls, driver, instrumented))
        monkeypatch.setitem(sys.modules, module.__name__, module)
    return calls


def test_instruments_only_installed_driver(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _install(monkeypatch, ("psycopg",))
    init_postgres()
    assert [call[:2] for call in calls] == [("psycopg", "instrument")]


def test_replaces_existing_instrumentation(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _install(monkeypatch, ("psycopg2",), instrumented=True)
    init_postgres()
    assert [call[:2] for call in calls] == [
        ("psycopg2", "uninstrument"),
        ("psycopg2", "instrument"),
    ]
    assert isinstance(calls[1][2], SafeTracerProvider)


def test_second_call_is_noop(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _install(monkeypatch, ("psycopg", "psycopg2"))
    init_postgres()
    init_postgres()
    assert [call[:2] for call in calls] == [("psycopg", "instrument"), ("psycopg2", "instrument")]


def test_no_driver_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    _install(monkeypatch, ())
    with pytest.raises(ConfigurationError, match=r"django-observe-kit\[postgres\]"):
        init_postgres()


def test_missing_instrumentor_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    _install(monkeypatch, ("psycopg",))
    monkeypatch.setitem(sys.modules, "opentelemetry.instrumentation.psycopg", None)
    with pytest.raises(ConfigurationError, match=r"django-observe-kit\[postgres\]"):
        init_postgres()
