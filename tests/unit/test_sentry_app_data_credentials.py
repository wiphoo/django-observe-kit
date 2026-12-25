"""Credential names are redacted in the data an application attaches to Sentry.

Events go through the real SDK (scope APIs, serializer, ``EventScrubber``) into a
capturing transport.
"""

import ast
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
    kept = {name: f"keep-{name}" for name in ("code", "key", "session", "sig")}
    empty = {"password": "", "token": None, "client_secret": ""}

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


class _Quoted:
    def __repr__(self) -> str:
        return "<User: O'Brien>"


def _wrap(depth: int, node: Any, pairs: bool) -> Any:
    for _ in range(depth):
        node = [["w", node]] if pairs else {"w": node}
    return node


@pytest.mark.parametrize("level", LEVELS)
@pytest.mark.parametrize("depth", range(8))
@pytest.mark.parametrize(
    "form",
    [
        pytest.param(lambda: [["password", SECRET], ["k", "v"]], id="variant-a"),
        pytest.param(lambda: {"password": SECRET}, id="variant-b"),
        pytest.param(lambda: [_Quoted(), {"password": SECRET}], id="variant-c"),
        pytest.param(lambda: [_Quoted(), ["password", SECRET]], id="variant-d"),
    ],
)
def test_credential_redaction_through_the_sdk(
    form: Callable[[], Any], depth: int, level: PiiLevel
) -> None:
    data = _wrap(depth, form(), isinstance(form(), list))

    for attach in (
        lambda s: s.set_extra("form", data),
        lambda s: s.set_context("c", {"form": data}),
        lambda s: sentry_sdk.add_breadcrumb(data={"form": data}),
    ):
        (sent,) = _capture(attach, level)
        assert SECRET not in json.dumps(sent)


_TEXTS = [
    pytest.param("{'password': 'SECRETVALUE'}", id="variant-a"),
    pytest.param('{"password": "SECRETVALUE"}', id="variant-b"),
    pytest.param("{'password': 'SECRETVALUE', 'k': 'v'}", id="variant-c"),
    pytest.param("[['password', 'SECRETVALUE'], ['k', 'v']]", id="variant-d"),
    pytest.param("[(b'password', b'SECRETVALUE')]", id="variant-e"),
    pytest.param("{'a': {'Token': ['SECRETVALUE']}, 'k': 1}", id="variant-f"),
    pytest.param("[['api_key', 'SECRETVALUE", id="variant-g"),
    pytest.param("{'password': 'a\\'SECRETVALUE'}", id="variant-h"),
    pytest.param("  [['password', 'SECRETVALUE']]", id="variant-i"),
    pytest.param("[[bytearray(b'password'), 'SECRETVALUE']]", id="variant-j"),
]


@pytest.mark.parametrize("text", _TEXTS)
def test_credential_redaction_variants_a(text: str) -> None:
    event: Event = {
        "extra": {"form": text},
        "exception": {"values": [{"stacktrace": {"frames": [{"vars": {"f": text}}]}}]},
    }

    out = scrub_event(event)

    assert "SECRETVALUE" not in str(out)
    assert scrub_event(out) == out


@pytest.mark.parametrize(
    "text",
    [
        pytest.param("{'password': 'x', 'k': ['a', 'b'], 'z': 1}", id="variant-a"),
        pytest.param("[['password', 'x'], ['k', 'v']]", id="variant-b"),
        pytest.param("{'a': {'token': ['x', 'y']}, 'k': (1, 2)}", id="variant-c"),
    ],
)
def test_redaction_keeps_structure(text: str) -> None:
    out = scrub_event({"extra": {"form": text}})["extra"]["form"]

    before, after = ast.literal_eval(text), ast.literal_eval(out)
    assert type(after) is type(before)
    assert len(after) == len(before)
    if isinstance(before, dict):
        assert after.keys() == before.keys()


@pytest.mark.parametrize(
    "text",
    [
        pytest.param("plain text mentioning the password policy", id="variant-a"),
        pytest.param("[1, 2, 3]", id="variant-b"),
        pytest.param("{'user': 'x', 'k': 'v'}", id="variant-c"),
        pytest.param("['password']", id="variant-d"),
        pytest.param("{'password': ''}", id="variant-e"),
        pytest.param("{'password': None}", id="variant-f"),
        pytest.param("password: 'x'", id="variant-g"),
    ],
)
def test_unchanged_cases(text: str) -> None:
    assert scrub_event({"extra": {"form": text}})["extra"]["form"] == text


@pytest.mark.parametrize(
    "text",
    [
        pytest.param('{"password": "x", "status": "ok"}', id="variant-a"),
        pytest.param('{"a": {"token": "x"}, "k": [1, 2]}', id="variant-b"),
    ],
)
def test_redaction_output_stays_well_formed(text: str) -> None:
    out = scrub_event({"extra": {"form": text}})["extra"]["form"]

    assert "x" not in out.replace("password", "").replace("token", "")
    assert json.loads(out).keys() == json.loads(text).keys()


@pytest.mark.parametrize(
    "text",
    [
        pytest.param('{"field": "password", "status": "ok"}', id="variant-a"),
        pytest.param("{'field': 'token', 'status': 'ok'}", id="variant-b"),
        pytest.param("['a', 'password', 'b']", id="variant-c"),
        pytest.param('{"message": "Set \'password\': true", "status": "ok"}', id="variant-f"),
    ],
)
def test_unchanged_cases_b(text: str) -> None:
    assert scrub_event({"extra": {"form": text}})["extra"]["form"] == text


def test_credential_redaction_variants_c() -> None:
    event: Event = {"extra": {"form": [["custom", {"api_key": SECRET}], "junk"]}}

    out = scrub_event(event, extra_mask=frozenset({"custom"}))

    assert SECRET not in str(out)


@pytest.mark.parametrize("place", ["extra", "contexts", "user", "tags"])
@pytest.mark.parametrize(
    "form",
    [
        pytest.param(lambda: [["password", SECRET], "junk"], id="variant-a"),
        pytest.param(lambda: [["password", SECRET], 5], id="variant-b"),
        pytest.param(lambda: [["password", SECRET], [1, 2]], id="variant-c"),
        pytest.param(lambda: [["password", SECRET], ["a", "b", "c"]], id="variant-d"),
        pytest.param(lambda: [["password", SECRET], [None, "v"]], id="variant-e"),
        pytest.param(lambda: [("password", SECRET), "junk"], id="variant-f"),
        pytest.param(lambda: {("password", SECRET), ("k", "v")}, id="variant-g"),
        pytest.param(lambda: frozenset({("password", SECRET)}), id="variant-h"),
        pytest.param(lambda: ["junk", ["w", [["password", SECRET], 5]]], id="variant-i"),
    ],
)
def test_credential_redaction_variants_b(place: str, form: Callable[[], Any]) -> None:
    event: Event = {place: {"a": {"Tags": form()}}}

    out = scrub_event(event)

    assert SECRET not in str(out)
    assert scrub_event(out) == out


@pytest.mark.parametrize(
    "text",
    [
        pytest.param("[<User: O'Brien>, {'password': 'SECRETVALUE'}]", id="variant-a"),
        pytest.param("[<User: O'Brien>, ['password', 'SECRETVALUE']]", id="variant-b"),
        pytest.param("[Don't, ('password', 'SECRETVALUE')]", id="variant-c"),
        pytest.param("{'a': <Foo it's>, 'password': 'SECRETVALUE'}", id="variant-d"),
        pytest.param("{\"msg\": \"x, 'password': 'SECRETVALUE'}", id="variant-e"),
        pytest.param('{\'msg\': \'x, "password": "SECRETVALUE"}', id="variant-f"),
        pytest.param(
            "{'api_key': <Credential: O'Brien>, 'token': 'SECRETVALUE', 'status': 'ok'}",
            id="variant-g",
        ),
        pytest.param("[('token', <Foo it's>), ('password', 'SECRETVALUE')]", id="variant-h"),
        pytest.param('["password", "SECRETVALUE", "email"]', id="variant-k"),
        pytest.param("[('token', 'SECRETVALUE', 'b')]", id="variant-l"),
        pytest.param("[['password', 'SECRETVALUE', 0], ['k', 'v']]", id="variant-m"),
        pytest.param(
            "{'api_key': <Credential: prefix, SECRETVALUE>, 'status': 'ok'}", id="variant-i"
        ),
        pytest.param("[['token', <Credential: a, b, SECRETVALUE>], ['k', 'v']]", id="variant-j"),
        pytest.param("{'api_key': [<Credential: ]SECRETVALUE>], 'status': 'ok'}", id="variant-n"),
        pytest.param("{'api_key': (<Credential: )SECRETVALUE>), 'status': 'ok'}", id="variant-o"),
        pytest.param("{'api_key': {<Credential: }SECRETVALUE>}, 'status': 'ok'}", id="variant-p"),
        pytest.param("{'api_key': <Credential: [SECRETVALUE>, 'status': 'ok'}", id="variant-q"),
        pytest.param(
            "{'api_key': <Credential: prefix > SECRETVALUE>, 'status': 'ok'}", id="variant-r"
        ),
        pytest.param("{'api_key': <C: a >, b >, SECRETVALUE>, 'status': 'ok'}", id="variant-s"),
        pytest.param("{'api_key': <Credential: ]SECRETVALUE>, 'status': 'ok'}", id="variant-t"),
        pytest.param("{'x': <User: 'friend>, 'api_key': 'SECRETVALUE'}", id="variant-u"),
        pytest.param("[('x', <User: \"friend>), ('api_key', 'SECRETVALUE')]", id="variant-v"),
        pytest.param("{'a': 1 < 2, 'api_key': 'SECRETVALUE'}", id="variant-w"),
        pytest.param("{'x': <User: friend, 'api_key': 'SECRETVALUE'}", id="variant-x"),
        pytest.param("{'api_key': [<Credential: prefix > ]SECRETVALUE>]}", id="variant-y"),
        pytest.param("{'api_key': (<C: a > )SECRETVALUE>), 'status': 'ok'}", id="variant-z"),
        pytest.param("[['token', [<C: a > ]SECRETVALUE>]], ['k', 'v']]", id="variant-za"),
    ],
)
def test_credential_redaction_variants_d(text: str) -> None:
    out = scrub_event({"extra": {"form": text}})

    form = out["extra"]["form"]
    assert form.count("[Filtered]") >= 1

    assert "SECRETVALUE" not in str(out)
    assert scrub_event(out) == out


@pytest.mark.parametrize(
    "text",
    [
        '{"password": ["<"], "status": "ok"}',
        "{'password': ['a < b', 'c'], 'status': 'ok'}",
        "{'password': ('<', '>'), 'status': 'ok'}",
        "[['token', ['<x']], ['status', 'ok']]",
    ],
)
def test_sibling_fields_survive_a_redacted_container(text: str) -> None:
    form = scrub_event({"extra": {"form": text}})["extra"]["form"]

    assert "[Filtered]" in form
    assert "ok" in form


def _grows_linearly(make: Callable[[int], str], small: int, runs: int = 2) -> None:
    import time

    def best(size: int) -> float:
        text = make(size)
        spans = []
        for _ in range(runs):
            started = time.perf_counter()
            scrub_event({"extra": {"form": text}})
            spans.append(time.perf_counter() - started)
        return min(spans)

    assert best(small * 4) < best(small) * 8  # linear is about 4x, quadratic about 16x


def test_text_scan_is_linear_for_nested_sequences() -> None:
    _grows_linearly(lambda n: '["password", ' * n + '"x"' + ", 0]" * n, 5_000)


@pytest.mark.parametrize(
    "unit",
    [
        pytest.param("['password', ", id="variant-a"),
        pytest.param("['password', 'x'], ", id="variant-b"),
        pytest.param("'password': 'x', ", id="variant-c"),
        pytest.param("O'Brien ['password', 'x'] ", id="variant-d"),
        pytest.param("['password', ['a', 'b'], ", id="variant-e"),
        pytest.param("{'a': <Foo {'password': 'x'}>, ", id="variant-f"),
    ],
)
def test_text_scan_is_linear(unit: str) -> None:
    _grows_linearly(lambda n: "[" + unit * (n // len(unit)), 500_000)


class _Shown:
    def __init__(self, text: str) -> None:
        self.text = text

    def __repr__(self) -> str:
        return self.text


@pytest.mark.parametrize("depth", [5, 8])
@pytest.mark.parametrize(
    "shown",
    [
        pytest.param("<Foo {'password': 'SECRETVALUE'}>", id="variant-a"),
        pytest.param("<Req headers={'token': 'SECRETVALUE'} x=1>", id="variant-b"),
        pytest.param("<Foo [['password', 'SECRETVALUE']]>", id="variant-c"),
        pytest.param("<Foo {'password': {'k': 'SECRETVALUE'}}>", id="variant-d"),
    ],
)
def test_nested_credentials_in_attached_objects_are_redacted(shown: str, depth: int) -> None:
    value: Any = [_Shown(shown)]
    for _ in range(depth):
        value = {"w": value}

    (sent,) = _capture(lambda s: s.set_extra("form", value))

    assert "SECRETVALUE" not in json.dumps(sent)


@pytest.mark.parametrize(
    "text",
    [
        "[<Foo {'password': 'SECRETVALUE'}>]",
        "{'a': <Req headers={'token': 'SECRETVALUE'} x=1>}",
        "[<Foo [['password', 'SECRETVALUE']]>]",
        "{'a': <Foo {'password': {'k': 'SECRETVALUE'}}>, 'b': 1}",
        "[<Foo {'password': 'SE,CRETVALUE'}>, 'z']",
        "{'x': <User: 'friend>, 'api_key': 'SECRETVALUE'}",
    ],
)
def test_nested_credentials_in_serialized_text_are_redacted(text: str) -> None:
    out = scrub_event({"extra": {"form": text}})

    assert "SECRETVALUE" not in str(out)
    assert "CRETVALUE" not in str(out)
