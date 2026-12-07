"""Email masking handles more text encodings."""

from __future__ import annotations

import json
import logging
import tracemalloc

import pytest
from django.http import HttpResponseNotFound
from django.test import RequestFactory
from django.utils.log import log_response

from observe_kit.logging.config import RequestFormatter
from observe_kit.otel.sanitize import scrub_span_text
from observe_kit.sentry.config import scrub_event
from observe_kit.sentry.scrub.emails import trim_masked_names

B = chr(92)  # a backslash


def escaped(text: str) -> str:
    return text.encode("unicode_escape").decode()


CASES = [
    ("john.josé@example.com", "j***@example.com"),
    ("jöhn.smith@example.com", "j***@example.com"),
    ("สมช@example.com", "***@example.com"),
    ("john\x01smith@example.com", "j***@example.com"),
]


@pytest.mark.parametrize(("address", "expected"), CASES)
def test_trimmed_in_span_text(address: str, expected: str) -> None:
    assert scrub_span_text(f"Not Found: /u/{escaped(address)}") == f"Not Found: /u/{expected}"


@pytest.mark.parametrize(("address", "expected"), CASES)
def test_trimmed_in_events(address: str, expected: str) -> None:
    text = f"Not Found: /u/{escaped(address)}"
    event = {"message": text, "breadcrumbs": {"values": [{"message": text}]}}

    result = scrub_event(event)

    assert result["message"] == f"Not Found: /u/{expected}"
    assert result["breadcrumbs"]["values"][0]["message"] == f"Not Found: /u/{expected}"


def test_trimmed_in_log_response(caplog: pytest.LogCaptureFixture) -> None:
    request = RequestFactory().get("/u/john.josé@example.com")
    with caplog.at_level(logging.WARNING, logger="django.request"):
        log_response(
            "Not Found: %s",
            request.path,
            response=HttpResponseNotFound(),
            request=request,
            logger=logging.getLogger("django.request"),
        )

    line = json.loads(RequestFormatter().format(caplog.records[-1]))

    assert line["message"] == "Not Found: /u/j***@example.com"


@pytest.mark.parametrize(
    ("masked", "expected"),
    [
        ("a***@x.com", "a***@x.com"),
        (f"C:{B}users{B}bob", f"C:{B}users{B}bob"),
        (f"a***@x.com{B}x***@corp.com", "a***@x.com***@corp.com"),
        (f"{B}u***@corp.com", "***@corp.com"),
    ],
)
def test_trim_only_removes_characters(masked: str, expected: str) -> None:
    assert trim_masked_names(masked) == expected


@pytest.mark.parametrize(
    "path",
    [
        f"C:{B}Users{B}user@example.com{B}report.txt",
        f"C:{B}Users{B}xavier@example.com",
        f"C:{B * 2}Users{B * 2}user@example.com",
    ],
)
def test_backslash_paths_keep_their_folders(path: str) -> None:
    expected = path.replace("user@", "u***@").replace("xavier@", "x***@")

    assert scrub_span_text(path) == expected
    assert scrub_event({"message": path})["message"] == expected


def test_trim_memory_stays_flat_on_long_text() -> None:
    text = "a" * 200_000 + f"{B}x***@"
    tracemalloc.start()
    try:
        trim_masked_names(text)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()

    assert peak < 5_000_000
