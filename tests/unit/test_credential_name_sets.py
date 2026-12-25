"""Every sink that reads the shared credential name lists handles the added names."""

from __future__ import annotations

import json
import logging
from collections.abc import Callable, Iterator
from typing import Any

import pytest
from django.test import RequestFactory

from observe_kit.audit.models import AuditLog
from observe_kit.audit.utils import audit
from observe_kit.conf import BODY_SECRET_KEYS, DROP_HEADERS, QUERY_SECRET_KEYS
from observe_kit.context import reset_request_context
from observe_kit.log_sanitize import sanitize_record
from observe_kit.otel.middleware import _sanitized_target
from observe_kit.otel.sanitize import scrub_span_text
from observe_kit.pii_rules import PiiConfig, PiiLevel, get_pii_config, sanitize_body, set_pii_config
from observe_kit.sentry import config
from observe_kit.sentry.config import _PiiOpts, _scrub_text

SECRET = "s3cretVALUE9"
CREDENTIAL_NAMES = [
    "password1",
    "password2",
    "old_password",
    "new_password1",
    "new_password2",
    "csrfmiddlewaretoken",
    "client_secret",
    "id_token",
]
HEADER_NAMES = [
    "proxy-authorization",
    "x-authorization",
    "x-auth-token",
    "x-token",
    "x-api-token",
    "x-vault-token",
    "x-secret",
    "x-csrftoken",
    "x-csrf-token",
    "x-xsrf-token",
    "x-hub-signature",
    "x-hub-signature-256",
    "stripe-signature",
    "x-slack-signature",
    "api-key",
]


@pytest.fixture(autouse=True)
def _isolate() -> Iterator[None]:
    reset_request_context()
    original = get_pii_config()
    set_pii_config(PiiConfig(levels={"logs": "BASIC", "otel": "BASIC", "audit": "BASIC"}))
    yield
    set_pii_config(original)
    reset_request_context()


def _scrub(event: dict[str, Any]) -> dict[str, Any]:
    return config.scrub_event(event, level=PiiLevel.BASIC)  # type: ignore[no-any-return]


def _stored(entry: AuditLog) -> Any:
    entry.refresh_from_db()
    return entry.extra


def _log_message(text: str) -> str:
    record = logging.LogRecord("app", logging.ERROR, __file__, 1, text, None, None)
    return sanitize_record(record, format_exception=str).getMessage()


def _sentry_text(text: str) -> str:
    return _scrub_text(text, _PiiOpts(level=PiiLevel.BASIC))


def _credential_sentry(name: str) -> None:
    out = _scrub(
        {
            "request": {
                "url": f"https://h.test/p?{name}={SECRET}&page=2",
                "query_string": f"{name}={SECRET}&page=2",
                "data": {name.upper(): SECRET, "other": "ok"},
            },
            "extra": {"form": {name: SECRET, "other": "ok"}},
        }
    )
    assert out["request"]["url"] == f"https://h.test/p?{name}=REDACTED&page=2"
    assert out["request"]["query_string"] == f"{name}=REDACTED&page=2"
    assert out["request"]["data"] == {name.upper(): "[Filtered]", "other": "ok"}
    assert out["extra"]["form"] == {name: "[Filtered]", "other": "ok"}


def _credential_text(name: str) -> None:
    for scrub in (scrub_span_text, _log_message, _sentry_text):
        assert scrub(f"failed {name}={SECRET}") == f"failed {name}=REDACTED"


def _credential_log_fields(name: str) -> None:
    body = {name: SECRET, "nested": [{name.upper(): SECRET}], "other": "ok"}
    cleaned = sanitize_body(body, PiiLevel.BASIC, redact_keys=BODY_SECRET_KEYS)
    assert cleaned == {name: "[Filtered]", "nested": [{name.upper(): "[Filtered]"}], "other": "ok"}


def _credential_audit(name: str) -> None:
    stored = _stored(audit(action="x", extra={name: SECRET, "other": "ok"}))
    assert stored == {name: "[Filtered]", "other": "ok"}


def _credential_otel_target(name: str) -> None:
    target = _sanitized_target(RequestFactory().get(f"/ok?{name}={SECRET}&page=2"))
    assert target == f"/ok?{name}=REDACTED&page=2"


def _header_sentry(name: str) -> None:
    env_key = "HTTP_" + name.upper().replace("-", "_")
    out = _scrub(
        {
            "request": {
                "url": f"https://h.test/p?{name}={SECRET}&page=2",
                "headers": {name.title(): SECRET, "Accept": "ok"},
                "env": {env_key: SECRET, "SERVER_NAME": "ok"},
            }
        }
    )
    assert out["request"]["url"] == "https://h.test/p?page=2"
    assert out["request"]["headers"] == {"Accept": "ok"}
    assert out["request"]["env"] == {"SERVER_NAME": "ok"}


def _header_log_fields(name: str) -> None:
    body = {name.title(): SECRET, "other": "ok"}
    assert sanitize_body(body, PiiLevel.BASIC) == {"other": "ok"}


def _header_audit(name: str) -> None:
    assert _stored(audit(action="x", extra={name.title(): SECRET, "other": "ok"})) == {
        "other": "ok"
    }


def _header_otel_target(name: str) -> None:
    target = _sanitized_target(RequestFactory().get(f"/ok?{name}={SECRET}&page=2"))
    assert target == f"/ok?{name}=REDACTED&page=2"


@pytest.mark.parametrize("name", CREDENTIAL_NAMES)
@pytest.mark.parametrize(
    "check",
    [
        _credential_sentry,
        _credential_text,
        _credential_log_fields,
        _credential_audit,
        _credential_otel_target,
    ],
    ids=lambda f: f.__name__.removeprefix("_credential_"),
)
def test_added_names_are_handled_by_every_sink(name: str, check: Callable[[str], None]) -> None:
    check(name)


@pytest.mark.parametrize("name", HEADER_NAMES)
@pytest.mark.parametrize(
    "check",
    [_header_sentry, _header_log_fields, _header_audit, _header_otel_target],
    ids=lambda f: f.__name__.removeprefix("_header_"),
)
def test_added_header_names_are_dropped_by_every_sink(
    name: str, check: Callable[[str], None]
) -> None:
    check(name)


def test_added_names_are_listed() -> None:
    assert set(CREDENTIAL_NAMES) <= QUERY_SECRET_KEYS & BODY_SECRET_KEYS
    assert set(HEADER_NAMES) <= DROP_HEADERS


def test_dropped_and_redacted_names_do_not_overlap() -> None:
    assert DROP_HEADERS.isdisjoint(QUERY_SECRET_KEYS)


@pytest.mark.parametrize(
    "name", ["code", "key", "session", "sig", "csrftoken", "sessionid", "user_password"]
)
def test_ordinary_names_are_kept(name: str) -> None:
    out = _scrub({"extra": {"form": {name: "keep", "nested": {name: "keep"}}}})

    assert out["extra"]["form"] == {name: "keep", "nested": {name: "keep"}}
    assert json.dumps(out).count("keep") == 2
    assert name not in DROP_HEADERS | BODY_SECRET_KEYS


@pytest.mark.parametrize(
    ("setting", "expected"),
    [
        ({"EXTRA_MASK_FIELDS": ["password1"]}, {"password1": "s3***"}),
        ({"EXTRA_DROP_HEADERS": ["password1"]}, {}),
    ],
)
def test_operator_rules_win_for_added_names(
    observe_kit_settings: Any, setting: dict[str, Any], expected: dict[str, Any]
) -> None:
    with observe_kit_settings(setting):
        assert _stored(audit(action="x", extra={"password1": SECRET})) == expected
