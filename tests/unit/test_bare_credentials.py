"""``token=...`` / ``?token=...`` in free text with no URL or path before it."""

from __future__ import annotations

import logging
import time
from collections.abc import Iterator

import pytest

from observe_kit.log_sanitize import sanitize_record
from observe_kit.otel.sanitize import scrub_span_text
from observe_kit.pii_rules import PiiConfig, PiiLevel, get_pii_config, set_pii_config
from observe_kit.sentry.config import _PiiOpts, _scrub_text, scrub_event

REDACTED_CASES = [
    ("token=s3cr3t", "token=REDACTED"),
    ("?token=s3cr3t", "?token=REDACTED"),
    ("bad request: token=s3cr3t", "bad request: token=REDACTED"),
    ("retry with ?token=s3cr3t now", "retry with ?token=REDACTED now"),
    ("?page=2&token=s3cr3t", "?page=2&token=REDACTED"),
    ("token=s3cr3t&password=s3cr3t", "token=REDACTED&password=REDACTED"),
    ("PASSWORD=s3cr3t", "PASSWORD=REDACTED"),
    ("auth failed (api_key=s3cr3t), retrying", "auth failed (api_key=REDACTED), retrying"),
    ("got password='s3 cr3t'.", "got password='REDACTED'."),
    ('secret="s3cr3t"', 'secret="REDACTED"'),
    ("{access_token=s3cr3t}", "{access_token=REDACTED}"),
    ("a;refresh_token=s3cr3t;b", "a;refresh_token=REDACTED"),
    ("password=s3,cr3t!x", "password=REDACTED"),
    ("line\ntoken=s3cr3t.\nnext", "line\ntoken=REDACTED.\nnext"),
    ("error:signature=s3cr3t", "error:signature=REDACTED"),
    ("see /cb?x=1 then token=s3cr3t", "see /cb?x=1 then token=REDACTED"),
]

UNCHANGED_CASES = [
    # not listed, or only the end of a longer name
    "client_secret=abc id_token=abc csrf_token=abc x-token=abc cfg.password=abc",
    "tokens=5 max_token=10 token_type=bearer passwordless=true",
    # listed for URL queries only: ordinary data in prose
    "code=404 key=user:1 session=expired sig=abc",
    # not an assignment
    "token == expected",
    "token = value",
    "token: abc",
    "the token= was empty",
    "password=, token=.",
    # nothing secret to hide
    "password=None token=null",
    "token=%s password=%(password)s secret={} api_key={key}",
    "password=? token=*** token=<redacted> token=REDACTED password=[Filtered]",
]


@pytest.fixture(autouse=True)
def _basic() -> Iterator[None]:
    original = get_pii_config()
    set_pii_config(PiiConfig(levels={"logs": "BASIC", "otel": "BASIC"}))
    yield
    set_pii_config(original)


def _log_message(text: str) -> str:
    record = logging.LogRecord("app", logging.ERROR, __file__, 1, text, None, None)
    return sanitize_record(record, format_exception=str).getMessage()


def _sentry_text(text: str) -> str:
    return _scrub_text(text, _PiiOpts(level=PiiLevel.BASIC))


SCRUBBERS = pytest.mark.parametrize(
    "scrub", [scrub_span_text, _log_message, _sentry_text], ids=["otel", "logs", "sentry"]
)


@SCRUBBERS
@pytest.mark.parametrize(("text", "expected"), REDACTED_CASES)
def test_bare_credential_is_redacted(scrub, text: str, expected: str) -> None:
    assert scrub(text) == expected
    assert scrub(expected) == expected


@SCRUBBERS
@pytest.mark.parametrize("text", UNCHANGED_CASES)
def test_other_text_is_left_alone(scrub, text: str) -> None:
    assert scrub(text) == text


def test_operator_rule_in_a_url_still_wins() -> None:
    opts = _PiiOpts(level=PiiLevel.BASIC, extra_mask=frozenset({"password"}))

    assert _scrub_text("GET /cb?a=1&password=s3cr3t", opts) == ("GET /cb?a=1&password=s3%2A%2A%2A")
    # Bare text never got the field rules, so it gets the stronger redaction.
    assert _scrub_text("password=s3cr3t", opts) == "password=REDACTED"


def test_sentry_event_text_is_redacted() -> None:
    event = {
        "exception": {"values": [{"type": "ValueError", "value": "bad ?token=s3cr3t"}]},
        "logentry": {"message": "token=%s", "formatted": "token=s3cr3t", "params": ["x"]},
        "message": "password=s3cr3t",
    }

    scrubbed = scrub_event(event, None, PiiLevel.BASIC)

    assert "s3cr3t" not in str(scrubbed)
    assert scrubbed["logentry"]["message"] == "token=%s"


def test_attached_strings_follow_the_documented_places() -> None:
    event = {
        "extra": {"note": "token=s3cr3t", "message": "token=s3cr3t"},
        "breadcrumbs": {"values": [{"message": "token=s3cr3t", "data": {"n": "token=x"}}]},
    }

    scrubbed = scrub_event(event, None, PiiLevel.BASIC)

    assert scrubbed["extra"] == {"note": "token=s3cr3t", "message": "token=REDACTED"}
    (crumb,) = scrubbed["breadcrumbs"]["values"]
    assert crumb == {"message": "token=REDACTED", "data": {"n": "token=x"}}


def test_filtered_values_are_left_as_filtered() -> None:
    event = {"message": "token=[Filtered] password=[Filtered]", "extra": {"token": "abc"}}

    scrubbed = scrub_event(event, None, PiiLevel.BASIC)

    assert scrubbed["message"] == "token=[Filtered] password=[Filtered]"
    assert scrubbed["extra"] == {"token": "[Filtered]"}


def test_none_level_leaves_it() -> None:
    set_pii_config(PiiConfig(levels={"logs": "NONE", "otel": "NONE"}))

    assert scrub_span_text("token=s3cr3t") == "token=s3cr3t"


@pytest.mark.parametrize(
    "unit", ["&token=a", " token=a", "token='", "?token=a", "password=....", "x?"]
)
def test_large_input_stays_linear(unit: str) -> None:
    text = unit * 40_000
    started = time.perf_counter()

    _log_message(text.replace("?", "&"))

    assert time.perf_counter() - started < 20
