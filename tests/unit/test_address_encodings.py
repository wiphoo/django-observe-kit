"""Email masking handles more text encodings."""

from __future__ import annotations

import json
import logging
from typing import Any, Callable, Dict, Tuple

import pytest
from django.http import HttpResponseNotFound
from django.test import RequestFactory
from django.utils.log import log_response

from observe_kit.logging.config import RequestFormatter
from observe_kit.pii_rules import _mask_value, replace_email_spans, replace_encoded_email_spans
from observe_kit.sentry.config import scrub_event

Replace = Callable[[str, Callable[[str], str]], Tuple[str, int]]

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


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (r"john.jos\xe9@example.com", "j***@example.com"),
        (r"john\u0e21smith@example.com", "j***@example.com"),
        (r"john\U0001f600@example.com", "j***@example.com"),
        (r"john@jos\xe9.example.com", "***"),
        (r"john@example.\u0e44\u0e17\u0e22", "***"),
    ],
)
def test_address_encodings(text: str, expected: str) -> None:
    assert replace_email_spans(text, _mask_value)[0] == expected


def test_percent_address_encodings() -> None:
    text = r"john.jos\xe9%40jos\xe9.com"

    assert replace_encoded_email_spans(text, lambda _: "X")[0] == "X"


def test_address_encodings_in_log_response(caplog: pytest.LogCaptureFixture) -> None:
    request = RequestFactory().get("/u/john.josé@example.com")
    with caplog.at_level(logging.WARNING, logger="django.request"):
        log_response(
            "Not Found: %s",
            request.path,
            response=HttpResponseNotFound(),
            request=request,
            logger=logging.getLogger("django.request"),
        )

    line = RequestFormatter().format(caplog.records[-1])

    assert "/u/j***@example.com" in line
    assert "john" not in line


@pytest.mark.parametrize("joiner", [r"\u2014", r"\xa0", r"\U0001f600"])
@pytest.mark.parametrize("second", ["bob.smith", "bob+smith"])
@pytest.mark.parametrize(
    ("at", "replace"), [("@", replace_email_spans), ("%40", replace_encoded_email_spans)]
)
def test_adjacent_addresses(joiner: str, second: str, at: str, replace: Replace) -> None:
    text = f"alice{at}corp.com{joiner}{second}{at}corp.com"

    result = replace(text, lambda _: "X")[0]

    assert result == "XX"
