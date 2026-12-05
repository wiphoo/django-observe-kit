"""observe_kit.otel.config imports under the opentelemetry-sdk 1.46 layout.

SDK 1.46.0 moved the logs SDK to ``opentelemetry.sdk.logs`` and deleted
``LoggingHandler`` from the SDK. These tests load a fresh copy of the module against
that layout, simulated with ``sys.modules`` when the installed SDK is older, so both
branches are covered whichever SDK runs the suite.
"""

from __future__ import annotations

import importlib
import importlib.util
import logging
import sys
import types
from collections.abc import Iterator
from typing import Any

import pytest

from observe_kit.otel import config as real_config

_PROBE = "observe_kit.otel._config_layout_probe"


@pytest.fixture
def new_layout_config(monkeypatch: pytest.MonkeyPatch) -> Iterator[types.ModuleType]:
    try:
        importlib.import_module("opentelemetry.sdk.logs")
    except ImportError:  # SDK < 1.46: alias the old modules at the new path
        old = importlib.import_module("opentelemetry.sdk._logs")
        old_export = importlib.import_module("opentelemetry.sdk._logs.export")
        monkeypatch.setitem(
            sys.modules, "opentelemetry.logs", importlib.import_module("opentelemetry._logs")
        )
        monkeypatch.setitem(sys.modules, "opentelemetry.sdk.logs", old)
        monkeypatch.setitem(sys.modules, "opentelemetry.sdk.logs.export", old_export)
        monkeypatch.delattr(old, "LoggingHandler", raising=False)  # as in 1.46
    spec = importlib.util.spec_from_file_location(_PROBE, real_config.__file__)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    module.__package__ = "observe_kit.otel"
    monkeypatch.setitem(sys.modules, _PROBE, module)
    spec.loader.exec_module(module)
    yield module


def test_imports_with_handler_from_instrumentation_logging(
    new_layout_config: types.ModuleType,
) -> None:
    handler_cls: Any = new_layout_config.LoggingHandler
    assert handler_cls.__module__ == "opentelemetry.instrumentation.logging.handler"
    assert new_layout_config.LoggerProvider.__module__.startswith("opentelemetry.sdk.")


def test_safe_handler_exports_sanitized_record(new_layout_config: types.ModuleType) -> None:
    from opentelemetry.sdk.logs import LoggerProvider
    from opentelemetry.sdk.logs.export import InMemoryLogRecordExporter, SimpleLogRecordProcessor

    exporter = InMemoryLogRecordExporter()
    provider = LoggerProvider()
    provider.add_log_record_processor(SimpleLogRecordProcessor(exporter))
    handler = new_layout_config._SafeOTelLogHandler(
        logger_provider=provider, **new_layout_config._LOG_HANDLER_KWARGS
    )
    try:
        raise ValueError("bad\ud800")
    except ValueError:
        record = logging.LogRecord(
            "app", logging.ERROR, __file__, 1, "msg %s", ("x\ud800",), sys.exc_info()
        )
    record.extra_obj = object()
    handler.emit(record)

    (finished,) = exporter.get_finished_logs()
    log = finished.log_record
    attrs = dict(log.attributes)
    assert log.body == "msg x�"
    assert "code.file.path" in attrs or "code.filepath" in attrs
    assert attrs["exception.type"] == "ValueError"
    assert all("\ud800" not in str(v) for v in attrs.values())
    assert isinstance(attrs["extra_obj"], str)
