"""The scrubber accepts any code point."""

from __future__ import annotations

import json
import logging
from typing import Any, Dict

import pytest

from observe_kit.logging.config import RequestFormatter
from observe_kit.sentry.config import scrub_event

ODD = "\ud800"
URL = f"/p?email=alice@example.com&x={ODD}"


@pytest.mark.parametrize(
    "event",
    [
        {"request": {"data": {"next": URL}}},
        {"message": URL},
        {"breadcrumbs": {"values": [{"message": URL}]}},
        {"request": {"query_string": f"email=alice@example.com&x={ODD}"}},
        {"message": f"see https://h.test/p?next=/a{ODD} b&email=alice@example.com"},
        {"extra": {f"k{ODD}": URL}},
    ],
)
def test_events_accept_any_code_point(event: Dict[str, Any]) -> None:
    result = scrub_event(event)

    assert result is not None
    assert "alice@" not in json.dumps(result)


def test_log_records_accept_any_code_point() -> None:
    record = logging.makeLogRecord({"msg": "got %s", "args": (URL,), "levelname": "ERROR"})

    line = RequestFormatter().format(record)

    assert "could not be sanitized" not in line
    assert "a***@example.com" in line
