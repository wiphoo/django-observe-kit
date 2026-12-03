"""Credential names are redacted in the data an application attaches to Sentry.

Events go through the real SDK (scope APIs, serializer, ``EventScrubber``) into a
capturing transport.
"""

import copy
import dataclasses
import enum
import io
import json
import logging
from array import array
from collections import OrderedDict, deque, namedtuple
from datetime import date, datetime, time, timedelta, timezone, tzinfo
from decimal import Decimal
from pathlib import PurePosixPath
from types import MappingProxyType
from typing import Any, Callable, Dict, Iterator, List, Optional
from unittest.mock import patch
from uuid import UUID

import pytest
import sentry_sdk
from django.http import QueryDict
from django.test import override_settings
from django.utils.translation import gettext_lazy
from sentry_sdk import serializer
from sentry_sdk import utils as sentry_utils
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
    """What reaches the wire for ``extra["form"] = value`` set by a user hook."""

    def hook(event: Event, hint: Dict[str, Any]) -> Event:
        event.setdefault("extra", {})["form"] = value
        return event

    (sent,) = _capture(lambda s: None, before_send=hook)
    return sent["extra"]["form"]


WHEN = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
WHEN_SENT = "2026-01-02T03:04:05.000000Z"
ONE = UUID(int=1)
ONE_SENT = "00000000-0000-0000-0000-000000000001"
FILTERED = "[Filtered]"


class _IntEnum(enum.IntEnum):
    A = 1


class _StrEnum(str, enum.Enum):
    A = "a"


class _PlainEnum(enum.Enum):
    A = SECRET


class _Str(str):
    def __str__(self) -> str:
        return SECRET

    __repr__ = __str__


class _Int(int):
    def __int__(self) -> int:
        raise AssertionError("custom text")

    def __repr__(self) -> str:
        return SECRET


class _Float(float):
    def __repr__(self) -> str:
        return SECRET


class _Bytes(bytes):
    def __bytes__(self) -> bytes:
        return SECRET.encode()

    def decode(self, *args: Any, **kwargs: Any) -> str:
        return SECRET


def _leaking_subclass(base: type) -> type:
    def text(self: Any, *args: Any) -> str:
        return SECRET

    names = ("__str__", "__repr__", "isoformat", "strftime", "__format__")
    return type(f"Leaking{base.__name__}", (base,), {name: text for name in names})


_Named = namedtuple("_Named", "first second")


@pytest.mark.parametrize(
    "value, expected",
    [
        # The safe types.
        (WHEN, WHEN_SENT),
        (WHEN.astimezone(timezone(timedelta(hours=7))), WHEN_SENT),
        ({"at": [WHEN]}, {"at": [WHEN_SENT]}),
        (date(2026, 1, 2), "2026-01-02"),
        (Decimal("1.5"), "1.5"),
        (ONE, ONE_SENT),
        ([None, True, 2, 2.5, "text"], [None, True, 2, 2.5, "text"]),
        (list(range(25)), list(range(25))),  # JSON data is not trimmed
        # Delivered by 0.1.0, so kept: the base type's value, never the subclass's text.
        (_IntEnum.A, 1),
        (_StrEnum.A, "a"),
        (_Str("base"), "base"),
        (_Int(3), 3),
        (_Float(1.5), 1.5),
        (b"abc", "abc"),
        (bytearray(b"abc"), "abc"),
        (_Bytes(b"abc"), "abc"),
        ({1}, [1]),
        (frozenset([1]), [1]),
        ((1, 2), [1, 2]),
        (OrderedDict(a=1), {"a": 1}),
        (_Named(1, 2), [1, 2]),
        (QueryDict("a=1&a=2"), {"a": "2"}),
        (MappingProxyType({"password": SECRET}), {"password": FILTERED}),
        ({b"password": SECRET}, {"password": FILTERED}),
        ([[b"password", SECRET]], [["password", FILTERED]]),
        # Subclasses of the other safe types are filtered.
        (_leaking_subclass(datetime)(2026, 1, 2), FILTERED),
        (_leaking_subclass(date)(2026, 1, 2), FILTERED),
        (_leaking_subclass(Decimal)("1"), FILTERED),
        # Everything else.
        (time(1, 2), FILTERED),
        (timedelta(1), FILTERED),
        (PurePosixPath(f"/{SECRET}"), FILTERED),
        (_PlainEnum.A, FILTERED),
        (float("nan"), FILTERED),
        (float("-inf"), FILTERED),
        (_Float("inf"), FILTERED),
        (1j, FILTERED),
        (range(2), FILTERED),
        (deque([SECRET]), FILTERED),
        (array("i", [1]), FILTERED),
        (memoryview(b"abc"), FILTERED),
        (object(), FILTERED),
        (gettext_lazy(SECRET), FILTERED),
    ],
)
def test_user_hook_value_is_kept_only_if_its_type_is_safe(value: Any, expected: Any) -> None:
    sent = _through_hook(value)

    assert sent == expected and type(sent) is type(expected)


def test_user_hook_custom_objects_are_filtered_without_running_their_code() -> None:
    calls: List[str] = []

    def spy(self: Any, *args: Any) -> str:
        calls.append(type(self).__name__)
        return SECRET

    hooks = {"__str__": spy, "__repr__": spy, "__sentry_repr__": spy, "__format__": spy}

    @dataclasses.dataclass(repr=False)
    class Credentials:
        password: str = SECRET

    @dataclasses.dataclass(repr=False)
    class ListCredentials(List[str]):
        password: str = SECRET

    objects: List[Any] = [Credentials(), ListCredentials()]
    for base in (object, dict, list, str, int):
        objects.append(type(f"Own{base.__name__}", (base,), dict(hooks))())
    for custom in (Credentials, ListCredentials):
        custom.__str__ = custom.__repr__ = spy  # type: ignore[method-assign,assignment]

    def processor(value: Any, hints: Dict[str, Any]) -> Any:
        calls.append("repr processor")
        return NotImplemented

    def hook(event: Event, hint: Dict[str, Any]) -> Event:
        serializer.global_repr_processors.append(processor)  # after the SDK serialized
        event["extra"] = {"v": objects}
        return event

    try:
        (sent,) = _capture(lambda s: None, before_send=hook)
    finally:
        serializer.global_repr_processors.remove(processor)

    assert sent["extra"]["v"] == [FILTERED] * len(objects)
    assert calls == []


def test_user_hook_custom_keys_are_filtered_with_their_values() -> None:
    sent = _through_hook({(1, 2): SECRET, _PlainEnum.A: SECRET, date(2026, 1, 2): "d", 7: "i"})

    assert sent == {FILTERED: FILTERED, "2026-01-02": "d", "7": "i"}


@pytest.mark.parametrize(
    "value, expected",
    [
        # A filtered entry must not stop the other pairs being read as pairs.
        ([["password", SECRET], object()], [["password", FILTERED], [FILTERED, FILTERED]]),
        # A name that cannot be told takes its value with it.
        ([gettext_lazy("password"), SECRET], [FILTERED, FILTERED]),
        ([[_PlainEnum.A, SECRET], ["token", SECRET]], [[FILTERED, FILTERED], ["token", FILTERED]]),
        (((object(), SECRET),), [[FILTERED, FILTERED]]),
    ],
)
def test_user_hook_pairs_fail_closed(value: Any, expected: Any) -> None:
    assert _through_hook(value) == expected


def test_user_hook_value_that_raises_is_filtered_alone() -> None:
    class BrokenZone(tzinfo):
        def utcoffset(self, when: Optional[datetime]) -> timedelta:
            raise RuntimeError(SECRET)

    class BrokenList(List[str]):
        def __iter__(self) -> Iterator[str]:
            raise RuntimeError(SECRET)

    sent = _through_hook([datetime(2026, 1, 2, tzinfo=BrokenZone()), BrokenList(), "kept"])

    assert sent == [FILTERED, FILTERED, "kept"]


def test_user_hook_safe_values_are_still_scrubbed() -> None:
    sent = _through_hook({"password": ONE, "who": _Str("alice@example.com")})

    assert sent == {"password": FILTERED, "who": "a***@example.com"}


@pytest.mark.parametrize(
    "module, name",
    [
        (serializer, "sequence_types"),
        (serializer, "global_repr_processors"),
        (sentry_utils, "format_timestamp"),
    ],
)
def test_user_hook_copy_does_not_depend_on_sdk_internals(
    module: Any, name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    with patch("observe_kit.sentry.config.sentry_sdk.init") as mock_init:
        init_sentry(
            dsn="https://k@sentry.invalid/1",
            environment="test",
            before_send=lambda event, hint: event,
        )
    monkeypatch.delattr(module, name)

    sent = mock_init.call_args[1]["before_send"]({"extra": {"at": [WHEN], "o": object()}}, {})

    assert sent == {"extra": {"at": [WHEN_SENT], "o": FILTERED}}


def test_user_hook_datetime_timestamps_are_delivered() -> None:
    def hook(event: Event, hint: Dict[str, Any]) -> Event:
        event["timestamp"] = WHEN
        event["breadcrumbs"] = {"values": [{"timestamp": WHEN, "message": "m"}]}
        return event

    (sent,) = _capture(lambda s: None, before_send=hook)

    assert sent["timestamp"] == WHEN_SENT
    assert sent["breadcrumbs"]["values"][0]["timestamp"] == WHEN_SENT


def test_objects_attached_before_the_hook_are_serialized_by_the_sdk_as_before() -> None:
    class Shown:
        def __repr__(self) -> str:
            return "Shown()"

    (sent,) = _capture(lambda s: s.set_extra("v", Shown()), before_send=lambda event, hint: event)

    assert sent["extra"]["v"] == "Shown()"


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
