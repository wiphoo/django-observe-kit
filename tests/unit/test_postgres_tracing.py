import asyncio
import importlib
import sqlite3
import sys
from collections.abc import Iterator
from types import ModuleType
from typing import Any

import pytest
from opentelemetry.instrumentation import dbapi
from opentelemetry.instrumentation.dbapi import instrument_connection
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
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
        ("db.query.parameter.0", "jane@x.com", DROP),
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
        setattr(
            module,
            "CursorTracer",
            type(
                "CursorTracer",
                (dbapi.CursorTracer,),
                {"get_operation_name": dbapi.CursorTracer.get_operation_name},
            ),
        )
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


@pytest.mark.parametrize("tracer_class", [type("CursorTracer", (dbapi.CursorTracer,), {}), None])
def test_unsupported_instrumentation_raises_before_instrumenting(
    monkeypatch: pytest.MonkeyPatch, tracer_class: Any
) -> None:
    calls = _install(monkeypatch, ("psycopg", "psycopg2"))
    module = sys.modules["opentelemetry.instrumentation.psycopg2"]
    if tracer_class is None:
        monkeypatch.delattr(module, "CursorTracer")
    else:
        monkeypatch.setattr(module, "CursorTracer", tracer_class)
    with pytest.raises(ConfigurationError, match="psycopg2 is not supported"):
        init_postgres()
    assert calls == []


def _stub(monkeypatch: pytest.MonkeyPatch, name: str, *classes: str) -> None:
    module = ModuleType(name)
    for class_name in classes:
        setattr(module, class_name, type(class_name, (), {}))
    monkeypatch.setitem(sys.modules, name, module)


@pytest.fixture
def real_instrumentors(monkeypatch: pytest.MonkeyPatch) -> dict[str, ModuleType]:
    """The real instrumentor modules, imported against stand-in drivers."""
    _stub(monkeypatch, "psycopg", "Connection", "AsyncConnection", "Cursor", "AsyncCursor")
    _stub(monkeypatch, "psycopg.sql", "Composable")
    _stub(monkeypatch, "psycopg2")
    _stub(monkeypatch, "psycopg2.extensions", "cursor")
    _stub(monkeypatch, "psycopg2.sql", "Composed")
    modules = {}
    for driver in ("psycopg", "psycopg2"):
        name = f"opentelemetry.instrumentation.{driver}"
        # setitem first, so that the module imported here is removed afterwards.
        monkeypatch.setitem(sys.modules, name, None)
        del sys.modules[name]
        modules[driver] = importlib.import_module(name)
    return modules


def _execute(module: ModuleType, mode: str, query_method: Any, sql: str) -> tuple[Any, str]:
    """Run ``sql`` through ``module.CursorTracer``; return the result and the metrics."""
    reader = InMemoryMetricReader()
    db_api = dbapi.DatabaseApiIntegration(
        "t", "postgresql", meter_provider=MeterProvider(metric_readers=[reader])
    )
    tracer = module.CursorTracer(db_api)
    cursor = sqlite3.connect(":memory:").cursor()
    if mode == "sync":
        result = tracer.traced_execution(cursor, query_method, sql)
    else:

        async def run(statement: str) -> Any:
            return query_method(statement)

        result = asyncio.run(tracer.traced_execution_async(cursor, run, sql))
    data = reader.get_metrics_data()
    assert data is not None
    return result, data.to_json()


_TRACERS = [("psycopg", "sync"), ("psycopg", "async"), ("psycopg2", "sync")]


@pytest.mark.parametrize("driver,mode", _TRACERS)
@pytest.mark.parametrize("sql", ["SELECT'jane@x.com'", "--jane@x.com\nSELECT 1"])
def test_metrics_hide_values(
    real_instrumentors: dict[str, ModuleType],
    monkeypatch: pytest.MonkeyPatch,
    driver: str,
    mode: str,
    sql: str,
) -> None:
    monkeypatch.setattr(dbapi, "_report_new", lambda mode: True, raising=False)
    init_postgres()
    cursor = sqlite3.connect(":memory:").cursor()
    _, metrics = _execute(real_instrumentors[driver], mode, cursor.execute, sql)
    assert "db.client.operation.duration" in metrics
    assert "jane" not in metrics


@pytest.mark.parametrize("driver,mode", _TRACERS)
@pytest.mark.parametrize("sql", ["   ", "/* c */"])
def test_query_without_words_reaches_the_driver(
    real_instrumentors: dict[str, ModuleType],
    monkeypatch: pytest.MonkeyPatch,
    driver: str,
    mode: str,
    sql: str,
) -> None:
    monkeypatch.setattr(dbapi, "_report_new", lambda mode: True, raising=False)
    init_postgres()

    def query_method(statement: str) -> None:
        raise sqlite3.ProgrammingError("empty query")

    with pytest.raises(sqlite3.ProgrammingError, match="empty query"):
        _execute(real_instrumentors[driver], mode, query_method, sql)


def test_reset_restores_operation_name(real_instrumentors: dict[str, ModuleType]) -> None:
    classes = [module.CursorTracer for module in real_instrumentors.values()]
    originals = [cls.__dict__["get_operation_name"] for cls in classes]
    init_postgres()
    assert all(c.__dict__["get_operation_name"] is not o for c, o in zip(classes, originals))
    postgres_integration._reset_for_tests()
    assert [c.__dict__["get_operation_name"] for c in classes] == originals
