"""Every sink that reads the shared credential name lists handles the added names."""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Callable, Iterator
from typing import Any

import pytest
import sentry_sdk
from django.test import RequestFactory
from sentry_sdk.scrubber import DEFAULT_DENYLIST

from observe_kit.audit.models import AuditLog
from observe_kit.audit.utils import audit
from observe_kit.conf import BODY_SECRET_KEYS, DROP_HEADERS, QUERY_SECRET_KEYS
from observe_kit.context import reset_request_context
from observe_kit.log_sanitize import sanitize_record
from observe_kit.otel.middleware import _sanitized_target
from observe_kit.otel.sanitize import scrub_span_text
from observe_kit.pii_rules import (
    PiiConfig,
    PiiLevel,
    get_pii_config,
    sanitize_body,
    sanitize_headers,
    sanitize_mapping,
    sanitize_query_params,
    set_pii_config,
)
from observe_kit.sentry import config
from observe_kit.sentry.config import _PiiOpts, _scrub_text
from tests.unit.test_sentry_app_data_credentials import _capture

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
    "user_password",
    "db_password",
    "email_host_password",
    "secret_key",
    "private_key",
    "auth_token",
    "aws_secret_access_key",
    "aws_session_token",
    "passphrase",
    "jwt",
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
    "x-gitlab-token",
    "x-telegram-bot-api-secret-token",
]


@pytest.fixture(autouse=True)
def _isolate() -> Iterator[None]:
    reset_request_context()
    original = get_pii_config()
    set_pii_config(PiiConfig(levels={"logs": "BASIC", "otel": "BASIC", "audit": "BASIC"}))
    yield
    set_pii_config(original)
    reset_request_context()


def _scrub(event: dict[str, Any], level: PiiLevel = PiiLevel.BASIC) -> dict[str, Any]:
    return config.scrub_event(event, level=level)


def _stored(entry: AuditLog) -> Any:
    entry.refresh_from_db()
    return entry.extra


def _log_message(text: str) -> str:
    record = logging.LogRecord("app", logging.ERROR, __file__, 1, text, None, None)
    return sanitize_record(record, format_exception=str).getMessage()


def _sentry_text(text: str, level: PiiLevel = PiiLevel.BASIC) -> str:
    return _scrub_text(text, _PiiOpts(level=level))


def _credential_sentry(name: str, level: PiiLevel) -> None:
    out = _scrub(
        {
            "request": {
                "url": f"https://h.test/p?{name}={SECRET}&page=2",
                "query_string": f"{name}={SECRET}&page=2",
                "data": {name.upper(): SECRET, "other": "ok"},
            },
            "extra": {"form": {name: SECRET, "other": "ok"}},
        },
        level,
    )
    assert out["request"]["url"] == f"https://h.test/p?{name}=REDACTED&page=2"
    assert out["request"]["query_string"] == f"{name}=REDACTED&page=2"
    assert out["request"]["data"] == {name.upper(): "[Filtered]", "other": "ok"}
    assert out["extra"]["form"] == {name: "[Filtered]", "other": "ok"}


def _credential_text(name: str, level: PiiLevel) -> None:
    for scrub in (scrub_span_text, _log_message):
        assert scrub(f"failed {name}={SECRET}") == f"failed {name}=REDACTED"
    assert _sentry_text(f"failed {name}={SECRET}", level) == f"failed {name}=REDACTED"


def _credential_log_fields(name: str, level: PiiLevel) -> None:
    body = {name: SECRET, "nested": [{name.upper(): SECRET}], "other": "ok"}
    cleaned = sanitize_body(body, level, redact_keys=BODY_SECRET_KEYS)
    assert cleaned == {name: "[Filtered]", "nested": [{name.upper(): "[Filtered]"}], "other": "ok"}


def _credential_audit(name: str, level: PiiLevel) -> None:
    stored = _stored(audit(action="x", extra={name: SECRET, "other": "ok"}))
    assert stored == {name: "[Filtered]", "other": "ok"}


def _credential_request_context(name: str, level: PiiLevel) -> None:
    """Headers and query parameters get field rules only, no credential redaction."""
    values = {name: SECRET, "other": "ok"}

    assert sanitize_headers(values, level) == values
    assert sanitize_query_params(values, level) == values


def _credential_otel_target(name: str, level: PiiLevel) -> None:
    target = _sanitized_target(RequestFactory().get(f"/ok?{name}={SECRET}&page=2"))
    assert target == f"/ok?{name}=REDACTED&page=2"


def _header_sentry(name: str, level: PiiLevel) -> None:
    env_key = "HTTP_" + name.upper().replace("-", "_")
    out = _scrub(
        {
            "request": {
                "url": f"https://h.test/p?{name}={SECRET}&page=2",
                "headers": {name.title(): SECRET, "Accept": "ok"},
                "env": {env_key: SECRET, "SERVER_NAME": "ok"},
            }
        },
        level,
    )
    assert out["request"]["url"] == "https://h.test/p?page=2"
    assert out["request"]["headers"] == {"Accept": "ok"}
    assert out["request"]["env"] == {"SERVER_NAME": "ok"}


def _header_log_fields(name: str, level: PiiLevel) -> None:
    body = {name.title(): SECRET, "other": "ok"}
    assert sanitize_body(body, level) == {"other": "ok"}


def _header_audit(name: str, level: PiiLevel) -> None:
    assert _stored(audit(action="x", extra={name.title(): SECRET, "other": "ok"})) == {
        "other": "ok"
    }


def _header_request_context(name: str, level: PiiLevel) -> None:
    values = {name.title(): SECRET, "other": "ok"}

    assert sanitize_headers(values, level) == {"other": "ok"}
    assert sanitize_query_params(values, level) == {"other": "ok"}
    assert sanitize_mapping(values, level, set(DROP_HEADERS), set(), set(), "") == {"other": "ok"}


def _header_otel_target(name: str, level: PiiLevel) -> None:
    target = _sanitized_target(RequestFactory().get(f"/ok?{name}={SECRET}&page=2"))
    assert target == f"/ok?{name}=REDACTED&page=2"


@pytest.mark.parametrize("level", [PiiLevel.BASIC, PiiLevel.SENSITIVE])
@pytest.mark.parametrize("name", CREDENTIAL_NAMES)
@pytest.mark.parametrize(
    "check",
    [
        _credential_sentry,
        _credential_text,
        _credential_log_fields,
        _credential_audit,
        _credential_request_context,
        _credential_otel_target,
    ],
    ids=lambda f: f.__name__.removeprefix("_credential_"),
)
def test_added_names_are_handled_by_every_sink(
    name: str, check: Callable[[str, PiiLevel], None], level: PiiLevel
) -> None:
    set_pii_config(PiiConfig(levels={sink: level.name for sink in ("logs", "otel", "audit")}))
    check(name, level)


@pytest.mark.parametrize("level", [PiiLevel.BASIC, PiiLevel.SENSITIVE])
@pytest.mark.parametrize("name", HEADER_NAMES)
@pytest.mark.parametrize(
    "check",
    [
        _header_sentry,
        _header_log_fields,
        _header_audit,
        _header_request_context,
        _header_otel_target,
    ],
    ids=lambda f: f.__name__.removeprefix("_header_"),
)
def test_added_header_names_are_dropped_by_every_sink(
    name: str, check: Callable[[str, PiiLevel], None], level: PiiLevel
) -> None:
    set_pii_config(PiiConfig(levels={sink: level.name for sink in ("logs", "otel", "audit")}))
    check(name, level)


def test_added_names_are_listed() -> None:
    assert set(CREDENTIAL_NAMES) <= QUERY_SECRET_KEYS & BODY_SECRET_KEYS
    assert set(HEADER_NAMES) <= DROP_HEADERS


def test_dropped_and_redacted_names_do_not_overlap() -> None:
    assert DROP_HEADERS.isdisjoint(QUERY_SECRET_KEYS)


@pytest.mark.parametrize(
    "name", ["code", "key", "session", "sig", "csrftoken", "sessionid", "my_password"]
)
def test_ordinary_names_are_kept(name: str) -> None:
    out = _scrub({"extra": {"form": {name: "keep", "nested": {name: "keep"}}}})

    assert out["extra"]["form"] == {name: "keep", "nested": {name: "keep"}}
    assert json.dumps(out).count("keep") == 2
    assert name not in DROP_HEADERS | BODY_SECRET_KEYS


LEVELS = [PiiLevel.BASIC, PiiLevel.SENSITIVE]


def _attach_everywhere(name: str) -> Callable[[Any], None]:
    def attach(scope: Any) -> None:
        scope.set_extra("form", {name: SECRET, "other": "ok"})
        scope.set_context("c", {name: SECRET})
        scope.set_tag(name, SECRET)
        scope.set_user({"data": {name: SECRET}})
        sentry_sdk.add_breadcrumb(data={name: SECRET})

        def request_fields(event: Any, hint: Any) -> Any:
            event["request"] = {
                "url": f"https://h.test/p?{name}={SECRET}&page=2",
                "headers": {name: SECRET},
                "data": {name: SECRET},
            }
            return event

        scope.add_event_processor(request_fields)

    return attach


def _sent_values(name: str, level: PiiLevel) -> dict[str, Any]:
    (sent,) = _capture(_attach_everywhere(name), level)
    return {
        "extra": sent["extra"]["form"],
        "context": sent["contexts"]["c"],
        "tags": sent["tags"],
        "user": sent["user"]["data"],
        "breadcrumb": sent["breadcrumbs"]["values"][-1]["data"],
        "data": sent["request"]["data"],
    }


@pytest.mark.parametrize("level", LEVELS)
@pytest.mark.parametrize("name", CREDENTIAL_NAMES)
def test_added_names_through_the_sdk_scope_apis(name: str, level: PiiLevel) -> None:
    values = _sent_values(name, level)

    assert values == {
        "extra": {name: "[Filtered]", "other": "ok"},
        "context": {name: "[Filtered]"},
        "tags": {name: "[Filtered]"},
        "user": {name: "[Filtered]"},
        "breadcrumb": {name: "[Filtered]"},
        "data": {name: "[Filtered]"},
    }


@pytest.mark.parametrize("level", LEVELS)
@pytest.mark.parametrize("name", HEADER_NAMES)
def test_added_header_names_through_the_sdk_scope_apis(name: str, level: PiiLevel) -> None:
    values = _sent_values(name, level)

    assert values == {
        "extra": {"other": "ok"},
        "context": {},
        "tags": {},
        "user": {},
        "breadcrumb": {},
        "data": {},
    }


def _hashed(value: str) -> str:
    return hashlib.sha256(("salt" + value).encode()).hexdigest()


def _credential_outputs(name: str, level: PiiLevel, settings: dict[str, Any]) -> list[Any]:
    """The value each sink writes for ``name`` under the operator ``settings``."""
    set_pii_config(PiiConfig(levels={"audit": level.name, "otel": level.name}))
    stored = _stored(audit(action="x", extra={name: SECRET}))
    fields = sanitize_body(
        {name: SECRET},
        level,
        extra_mask=frozenset(settings.get("EXTRA_MASK_FIELDS", ())),
        extra_hash=frozenset(settings.get("EXTRA_HASH_FIELDS", ())),
        hash_salt="salt",
        redact_keys=BODY_SECRET_KEYS,
    )
    sent = _sent_values(name, level)
    target = _sanitized_target(RequestFactory().get(f"/ok?{name}={SECRET}&page=2"))
    return [stored[name], fields[name], sent["extra"][name], sent["data"][name], target]


@pytest.mark.parametrize("level", LEVELS)
@pytest.mark.parametrize(
    ("setting", "expected"),
    [
        ({"EXTRA_MASK_FIELDS": ["NAME"]}, {"BASIC": "s3***", "SENSITIVE": "s3***"}),
        ({"EXTRA_HASH_FIELDS": ["NAME"]}, {"BASIC": "[Filtered]", "SENSITIVE": _hashed(SECRET)}),
    ],
    ids=["mask", "hash"],
)
@pytest.mark.parametrize("name", CREDENTIAL_NAMES)
def test_operator_rules_win_for_added_credential_names(
    observe_kit_settings: Any,
    name: str,
    setting: dict[str, Any],
    expected: dict[str, str],
    level: PiiLevel,
) -> None:
    config_ = {key: [name] for key in setting} | {"PII_HASH_SALT": "salt"}
    with observe_kit_settings(config_):
        stored, fields, extra, data, target = _credential_outputs(name, level, config_)

    want = expected[level.name]
    data_want = want
    if name in DEFAULT_DENYLIST:
        # The SDK's own scrubber filters this name at the top level of request data
        # first, so the rule sees the text ``[Filtered]``. A hash is active at
        # ``SENSITIVE`` only.
        if "EXTRA_MASK_FIELDS" in setting:
            data_want = "[F***"
        elif level is PiiLevel.SENSITIVE:
            data_want = _hashed("[Filtered]")
    assert [stored, fields, extra] == [want] * 3
    assert data == data_want
    assert target == f"/ok?{name}=REDACTED&page=2"


@pytest.mark.parametrize("level", LEVELS)
@pytest.mark.parametrize("rule", ["EXTRA_MASK_FIELDS", "EXTRA_HASH_FIELDS"])
@pytest.mark.parametrize("name", HEADER_NAMES)
def test_added_header_names_are_removed_despite_operator_rules(
    observe_kit_settings: Any, name: str, rule: str, level: PiiLevel
) -> None:
    config_ = {rule: [name], "PII_HASH_SALT": "salt"}
    set_pii_config(PiiConfig(levels={"audit": level.name, "otel": level.name}))
    with observe_kit_settings(config_):
        stored = _stored(audit(action="x", extra={name: SECRET, "other": "ok"}))
        fields = sanitize_body(
            {name: SECRET, "other": "ok"},
            level,
            extra_mask=frozenset(config_.get("EXTRA_MASK_FIELDS", ())),
            extra_hash=frozenset(config_.get("EXTRA_HASH_FIELDS", ())),
            hash_salt="salt",
        )
        sent = _sent_values(name, level)
        target = _sanitized_target(RequestFactory().get(f"/ok?{name}={SECRET}&page=2"))

    assert stored == fields == {"other": "ok"}
    assert sent["extra"] == {"other": "ok"}
    assert sent["data"] == {}
    assert target == f"/ok?{name}=REDACTED&page=2"


@pytest.mark.parametrize(
    "name",
    [
        "private_key_id",
        "secret_key_base",
        "jwt_expiry",
        "token_count",
        "x_password",
        "secret-key",
        "secretKey",
        "auth_token_count",
    ],
)
def test_lookalike_names_are_kept(name: str) -> None:
    out = _scrub(
        {"request": {"url": f"https://h.test/p?{name}=keep"}, "extra": {"form": {name: "keep"}}}
    )

    assert out["request"]["url"] == f"https://h.test/p?{name}=keep"
    assert out["extra"]["form"] == {name: "keep"}
    assert _stored(audit(action="x", extra={name: "keep"})) == {name: "keep"}
    assert name not in QUERY_SECRET_KEYS | DROP_HEADERS


@pytest.mark.parametrize("name", CREDENTIAL_NAMES)
def test_added_names_empty_values_and_upper_case(name: str) -> None:
    stored = _stored(audit(action="x", extra={name: "", name.upper(): SECRET}))
    assert stored == {name: "", name.upper(): "[Filtered]"}
    assert _stored(audit(action="x", extra={name: None})) == {name: None}


@pytest.mark.parametrize("value", [{"a": 1}, ["x"], True])
@pytest.mark.parametrize("name", CREDENTIAL_NAMES)
def test_added_names_redact_non_string_values_whole(name: str, value: Any) -> None:
    assert _stored(audit(action="x", extra={name: value})) == {name: "[Filtered]"}


@pytest.mark.parametrize("level", LEVELS)
@pytest.mark.parametrize("name", CREDENTIAL_NAMES)
def test_added_names_in_attached_text_and_lists(name: str, level: PiiLevel) -> None:
    def attach(scope: Any) -> None:
        scope.set_extra("note", f"{name}='{SECRET}'")
        scope.set_extra("items", [name, SECRET, "tail"])

    (sent,) = _capture(attach, level)

    assert sent["extra"]["note"] == "[Filtered]"
    assert sent["extra"]["items"] == [name, "[Filtered]", "tail"]


@pytest.mark.parametrize("name", CREDENTIAL_NAMES)
def test_rescrub_is_stable(name: str) -> None:
    once = scrub_span_text(f"{name}={SECRET}")
    assert once == f"{name}=REDACTED"
    assert scrub_span_text(once) == once

    event = {"extra": {"form": {name: "[Filtered]"}}}
    assert _scrub(event) == event
