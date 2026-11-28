"""Credential names are redacted in the data an application attaches to Sentry.

Events go through the real SDK (scope APIs, serializer, ``EventScrubber``) into a
capturing transport.
"""

import copy
import io
import json
import logging
from collections import deque
from datetime import date, datetime, timezone
from decimal import Decimal
from types import MappingProxyType
from typing import Any, Callable, Dict, Iterator, List, Optional
from unittest.mock import patch

import pytest
import sentry_sdk
from django.test import override_settings
from sentry_sdk import serializer
from sentry_sdk.envelope import Envelope
from sentry_sdk.integrations.logging import LoggingIntegration
from sentry_sdk.transport import Transport

from observe_kit.conf import BODY_SECRET_KEYS
from observe_kit.pii_rules import PiiLevel
from observe_kit.sentry import config
from observe_kit.sentry.config import init_sentry, scrub_event

Event = Dict[str, Any]
SECRET = "hunter2-RAW"
LEVELS = [PiiLevel.BASIC, PiiLevel.SENSITIVE]
_WIRE: List[str] = []


class _CapturingTransport(Transport):
    def __init__(self) -> None:
        super().__init__()
        self.events: List[Event] = []

    def capture_envelope(self, envelope: Envelope) -> None:
        buffer = io.BytesIO()
        envelope.serialize_into(buffer)  # every item, attachments included
        _WIRE.append(buffer.getvalue().decode())
        event = envelope.get_event()
        if event is not None:
            # What the HTTP transport would put on the wire; fails on cycles.
            self.events.append(json.loads(json.dumps(event, allow_nan=False)))


def _capture(
    attach: Callable[[Any], None],
    level: PiiLevel = PiiLevel.BASIC,
    before_send: Optional[Callable[..., Any]] = None,
    **message_kwargs: Any,
) -> List[Event]:
    with patch("observe_kit.sentry.config.sentry_sdk.init") as mock_init:
        init_sentry(
            dsn="https://k@sentry.invalid/1",
            environment="test",
            pii_level=level,
            before_send=before_send,
        )
    options = dict(mock_init.call_args[1])
    del options["integrations"]  # would patch Django globally
    transport = _CapturingTransport()
    client = sentry_sdk.Client(**options, transport=transport, default_integrations=False)
    with sentry_sdk.isolation_scope(), sentry_sdk.new_scope() as scope:
        scope.set_client(client)
        attach(scope)
        sentry_sdk.capture_message("hello", **message_kwargs)
    return transport.events


ATTACH: Dict[str, Callable[[Any], None]] = {
    "extra-nested": lambda s: s.set_extra("form", {"password": SECRET}),
    "extra-deeper-in-list": lambda s: s.set_extra("forms", [{"a": {"Token": SECRET}}]),
    "extra-pair-list": lambda s: s.set_extra("form", [["api_key", SECRET]]),
    "extra-tuple": lambda s: s.set_extra("form", ({"secret": SECRET},)),
    "extra-under-walk-key": lambda s: s.set_extra("value", {"password": SECRET}),
    "extra-container-value": lambda s: s.set_extra("form", {"password": [SECRET]}),
    "extra-access_token": lambda s: s.set_extra("access_token", SECRET),
    "extra-refresh_token": lambda s: s.set_extra("refresh_token", SECRET),
    "extra-signature": lambda s: s.set_extra("signature", SECRET),
    "context": lambda s: s.set_context("c", {"password": SECRET}),
    "context-nested": lambda s: s.set_context("c", {"d": {"passwd": SECRET}}),
    "tag": lambda s: s.set_tag("password", SECRET),
    "user": lambda s: s.set_user({"access_token": SECRET}),
    "user-nested": lambda s: s.set_user({"data": {"password": SECRET}}),
    "breadcrumb": lambda s: sentry_sdk.add_breadcrumb(data={"access_token": SECRET}),
    "breadcrumb-nested": lambda s: sentry_sdk.add_breadcrumb(data={"f": {"password": SECRET}}),
}


@pytest.mark.parametrize("level", LEVELS)
@pytest.mark.parametrize("name", ATTACH)
def test_attached_credentials_are_redacted(name: str, level: PiiLevel) -> None:
    (sent,) = _capture(ATTACH[name], level)

    assert SECRET not in json.dumps(sent)
    assert "[Filtered]" in json.dumps(sent)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"extras": {"f": {"password": SECRET}}},
        {"contexts": {"c": {"token": SECRET}}},
        {"tags": {"api_key": SECRET}},
        {"user": {"data": {"secret": SECRET}}},
    ],
)
def test_capture_message_data_is_redacted(kwargs: Dict[str, Any]) -> None:
    (sent,) = _capture(lambda s: None, **kwargs)

    assert SECRET not in json.dumps(sent)


def test_only_listed_names_are_redacted() -> None:
    kept = {name: f"keep-{name}" for name in ("code", "key", "session", "sig", "client_secret")}
    empty = {"password": "", "token": None}

    (sent,) = _capture(lambda s: s.set_extra("data", {**kept, "nothing": empty}))

    assert sent["extra"]["data"] == {**kept, "nothing": empty}
    assert not {"code", "key", "session", "sig"} & BODY_SECRET_KEYS


@pytest.mark.parametrize(
    "settings, expected",
    [({"EXTRA_MASK_FIELDS": ["password"]}, "hu***"), ({"EXTRA_DROP_HEADERS": ["password"]}, None)],
)
def test_operator_rules_win(settings: Dict[str, Any], expected: Optional[str]) -> None:
    with override_settings(OBSERVE_KIT=settings):
        (sent,) = _capture(lambda s: s.set_extra("form", {"password": SECRET}))

    assert sent["extra"]["form"].get("password") == expected


def test_none_level_sends_data_as_attached() -> None:
    (sent,) = _capture(ATTACH["extra-nested"], PiiLevel.NONE)

    assert sent["extra"]["form"] == {"password": SECRET}


def test_application_objects_are_not_mutated() -> None:
    form = {"password": SECRET, "rows": [{"token": SECRET}], "pair": ({"secret": SECRET},)}
    original = copy.deepcopy(form)

    def attach(scope: Any) -> None:
        scope.set_extra("form", form)
        scope.set_context("c", form)
        scope.set_user(dict(form))  # the SDK EventScrubber edits this dict in place
        sentry_sdk.add_breadcrumb(data=dict(form))  # and this one

    (sent,) = _capture(attach, before_send=lambda event, hint: {**event, "tags": form})
    scrub_event({"extra": {"form": form}, "contexts": {"c": form}, "user": form})

    assert form == original
    assert SECRET not in json.dumps(sent)


@pytest.mark.parametrize("level", LEVELS)
def test_credentials_added_by_user_hook_are_redacted(level: PiiLevel) -> None:
    form = {"password": SECRET}

    def hook(event: Event, hint: Dict[str, Any]) -> Event:
        event.setdefault("extra", {}).update({"password": SECRET, "form": form})
        event["contexts"] = {"c": {"token": SECRET}}
        event["user"] = {"access_token": SECRET}
        event["tags"] = [("password", SECRET)]
        event["breadcrumbs"] = {"values": [{"data": form}]}
        event["logentry"] = {"message": "m", "params": {"password": SECRET}}
        return event

    (sent,) = _capture(lambda s: None, level, before_send=hook)

    assert SECRET not in json.dumps(sent)
    assert sent["extra"]["password"] == "[Filtered]"
    assert form == {"password": SECRET}


def test_cycles_from_user_hook_are_cut() -> None:
    cycle: Dict[str, Any] = {"password": SECRET}
    cycle["self"] = cycle
    loop: List[Any] = [cycle]
    loop.append(loop)

    def hook(event: Event, hint: Dict[str, Any]) -> Event:
        event["extra"] = {"cycle": cycle, "loop": loop}
        return event

    (sent,) = _capture(lambda s: None, before_send=hook)

    assert SECRET not in json.dumps(sent)
    assert sent["extra"]["cycle"] == {"password": "[Filtered]", "self": "[Filtered]"}
    assert cycle["self"] is cycle and cycle["password"] == SECRET


def test_deep_data_from_user_hook_is_cut() -> None:
    deep: Dict[str, Any] = {"password": SECRET}
    for _ in range(5000):
        deep = {"next": deep}

    def hook(event: Event, hint: Dict[str, Any]) -> Event:
        event["extra"] = {"deep": deep}
        return event

    (sent,) = _capture(lambda s: None, before_send=hook)

    assert SECRET not in json.dumps(sent)
    assert "[Filtered]" in json.dumps(sent)


def test_widely_shared_data_from_user_hook_is_bounded() -> None:
    shared: List[Any] = ["x"]
    for _ in range(40):  # 2**40 paths
        shared = [shared, shared]

    def hook(event: Event, hint: Dict[str, Any]) -> Event:
        event["extra"] = {"shared": shared}
        return event

    (sent,) = _capture(lambda s: None, before_send=hook)

    assert "[Filtered]" in json.dumps(sent)


def _through_hook(value: Any) -> Any:
    """What reaches the wire for ``extra["v"] = value`` set by a user hook."""

    def hook(event: Event, hint: Dict[str, Any]) -> Event:
        event.setdefault("extra", {})["v"] = value
        return event

    (sent,) = _capture(lambda s: None, before_send=hook)
    return sent["extra"]["v"]


WHEN = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
WHEN_SENT = "2026-01-02T03:04:05.000000Z"


class _Hidden:
    def __repr__(self) -> str:
        return "Hidden(masked)"

    def __str__(self) -> str:
        return SECRET


class _SentryRepr:
    def __sentry_repr__(self) -> str:
        return "shown by __sentry_repr__"

    def __repr__(self) -> str:
        return SECRET


class _SentryReprDict(Dict[str, str]):
    def __sentry_repr__(self) -> str:
        return "closed dict"


class _SentryReprList(List[str]):
    def __sentry_repr__(self) -> str:
        return "closed list"


class _SentryReprStr(str):
    def __sentry_repr__(self) -> str:
        return "closed str"


class _BrokenRepr:
    def __repr__(self) -> str:
        raise RuntimeError(SECRET)


@pytest.mark.parametrize(
    "value, expected",
    [
        (WHEN, WHEN_SENT),
        ({"at": [WHEN]}, {"at": [WHEN_SENT]}),
        (date(2026, 1, 2), "datetime.date(2026, 1, 2)"),
        (Decimal("1.5"), "Decimal('1.5')"),
        (float("nan"), "nan"),
        (_Hidden(), "Hidden(masked)"),
        (_SentryRepr(), "shown by __sentry_repr__"),
        (_SentryReprDict(inner=SECRET), "closed dict"),
        (_SentryReprList([SECRET]), "closed list"),
        (_SentryReprStr(SECRET), "closed str"),
        (_BrokenRepr(), "<broken repr>"),
        (deque([1]), "deque([1])"),
        (b"abc", "abc"),
        ({1}, [1]),
        ({(1, 2): "x"}, {"(1, 2)": "x"}),
        (MappingProxyType({"password": SECRET}), {"password": "[Filtered]"}),
        (list(range(25)), list(range(25))),  # JSON data is not trimmed again
    ],
)
def test_user_hook_values_are_sent_as_the_sdk_shows_them(value: Any, expected: Any) -> None:
    assert _through_hook(value) == expected


def test_user_hook_object_text_is_still_scrubbed() -> None:
    class Contact:
        def __repr__(self) -> str:
            return "Contact(alice@example.com, https://h.test/p?token=hunter2-RAW)"

    assert _through_hook(Contact()) == "Contact(a***@example.com, https://h.test/p?token=REDACTED)"


def test_user_hook_values_honour_sdk_repr_processors() -> None:
    def processor(value: Any, hints: Dict[str, Any]) -> Any:
        return "processed" if isinstance(value, _Hidden) or value == [SECRET] else NotImplemented

    serializer.global_repr_processors.append(processor)
    try:
        sent = _through_hook({"a": _Hidden(), "b": [SECRET]})
    finally:
        serializer.global_repr_processors.remove(processor)

    assert sent == {"a": "processed", "b": "processed"}


def test_user_hook_datetime_timestamps_are_delivered() -> None:
    def hook(event: Event, hint: Dict[str, Any]) -> Event:
        event["timestamp"] = WHEN
        event["breadcrumbs"] = {"values": [{"timestamp": WHEN, "message": "m"}]}
        return event

    (sent,) = _capture(lambda s: None, before_send=hook)

    assert sent["timestamp"] == WHEN_SENT
    assert sent["breadcrumbs"]["values"][0]["timestamp"] == WHEN_SENT


PLACEHOLDER = "observe_kit: an error event could not be sanitized and was replaced by this one"


@pytest.fixture
def failure_log(monkeypatch: pytest.MonkeyPatch) -> Iterator[List[logging.LogRecord]]:
    monkeypatch.setattr(config, "_last_failure_warning", float("-inf"))
    records: List[logging.LogRecord] = []
    handler = logging.Handler()
    handler.emit = records.append  # type: ignore[method-assign]
    logger = logging.getLogger("observe_kit.sentry.config.failures")
    logger.addHandler(handler)
    try:
        yield records
    finally:
        logger.removeHandler(handler)


@pytest.mark.parametrize("failing", ["scrub_event", "_detached_json"])
def test_scrubbing_failure_sends_a_placeholder_without_app_data(
    failing: str, failure_log: List[logging.LogRecord]
) -> None:
    ids: List[str] = []

    def attach(scope: Any) -> None:
        scope.set_user({"id": SECRET})
        scope.set_tag("t", SECRET)
        scope.set_extra("e", SECRET)
        scope.set_context("c", {"v": SECRET})
        scope.add_attachment(bytes=SECRET.encode(), filename=f"{SECRET}.txt")
        scope.fingerprint = [SECRET]
        sentry_sdk.add_breadcrumb(message=SECRET)

    def hook(event: Event, hint: Dict[str, Any]) -> Event:
        ids.append(event["event_id"])
        return event

    with patch(f"observe_kit.sentry.config.{failing}", side_effect=RuntimeError(SECRET)):
        (sent,) = _capture(attach, before_send=hook)

    assert SECRET not in _WIRE[-1]
    assert [sent.pop("event_id")] == ids
    assert sent.pop("timestamp").endswith("Z")
    assert sent == {
        "message": PLACEHOLDER,
        "level": "error",
        "platform": "python",
        "environment": "test",
        "fingerprint": ["observe_kit.sanitize_failure"],
    }
    (record,) = failure_log
    assert record.levelno == logging.WARNING and record.exc_info is None
    assert "RuntimeError" in record.getMessage() and SECRET not in record.getMessage()


def test_failure_warning_is_rate_limited(
    failure_log: List[logging.LogRecord], monkeypatch: pytest.MonkeyPatch
) -> None:
    now = [1000.0]
    monkeypatch.setattr(config.time, "monotonic", lambda: now[0])
    with patch("observe_kit.sentry.config.scrub_event", side_effect=RuntimeError):
        for step in (0.0, 1.0, 58.0, 2.0):
            now[0] += step
            assert len(_capture(lambda s: None)) == 1

    assert len(failure_log) == 2


def test_failure_warning_cannot_reach_sentry(failure_log: List[logging.LogRecord]) -> None:
    # A Sentry client that turns every warning into an event and a breadcrumb.
    transport = _CapturingTransport()
    client = sentry_sdk.Client(
        dsn="https://k@sentry.invalid/1",
        transport=transport,
        default_integrations=False,
        integrations=[LoggingIntegration(level=logging.INFO, event_level=logging.WARNING)],
    )
    with sentry_sdk.isolation_scope(), sentry_sdk.new_scope() as scope:
        scope.set_client(client)
        config._warn_failure("scrubbing", RuntimeError(), "the event was dropped")
        sentry_sdk.capture_message("after")

    assert len(failure_log) == 1
    assert [event["message"] for event in transport.events] == ["after"]
    assert not transport.events[0].get("breadcrumbs", {}).get("values")


@pytest.mark.parametrize("failing", ["scrubber", "user-hook"])
def test_hooks_never_raise(failing: str, failure_log: List[logging.LogRecord]) -> None:
    def boom(*args: Any) -> Any:
        raise RuntimeError(SECRET)

    with patch("observe_kit.sentry.config.sentry_sdk.init") as mock_init:
        init_sentry(
            dsn="https://k@sentry.invalid/1",
            environment="test",
            before_send=boom if failing == "user-hook" else None,
        )
    options = mock_init.call_args[1]
    with patch("observe_kit.sentry.config.scrub_event", side_effect=boom):
        sent = options["before_send"]({"extra": {"e": SECRET}}, {})
        # A raising user hook drops the event, as documented; our own failure does not.
        if failing == "user-hook":
            assert sent is None
        else:
            assert sent["message"] == PLACEHOLDER and SECRET not in str(sent)
        # Only an error event can be replaced.
        assert options["before_send"]({"type": "check_in"}, {}) is None
        assert options["before_send_transaction"]({"type": "transaction"}, {}) is None

    assert len(failure_log) == 1
    assert SECRET not in failure_log[0].getMessage()


def test_span_data_and_frame_vars_are_redacted() -> None:
    event: Event = {
        "spans": [{"data": {"f": {"password": SECRET}}, "tags": {"token": SECRET}}],
        "exception": {
            "values": [{"stacktrace": {"frames": [{"vars": {"f": {"secret": SECRET}}}]}}]
        },
    }

    assert SECRET not in str(scrub_event(event))
