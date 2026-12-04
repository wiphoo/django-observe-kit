"""A bad value, or a changed ``sentry-sdk``, costs only what it must on the Sentry path."""

import collections
import datetime
import enum
import logging
import types
from typing import Any, Dict, List

import pytest
from django.utils.translation import gettext_lazy
from sentry_sdk import serializer, utils
from sentry_sdk.serializer import global_repr_processors

from observe_kit.conf import BODY_REDACTED
from observe_kit.sentry import log_objects, logs

from .test_sentry_log_records import EMAIL, LOGGER, Sentry, sentry

__all__ = ["sentry"]  # the imported fixture

# Assembled at runtime: the SDK also sends the source lines around each frame.
HIDDEN = "zzq" + "hidden"
KEPT = "zzq" + "kept"
LOG_CALLS = ["error", "info"]  # an event, and a breadcrumb on the next event
UTC = datetime.timezone.utc


def _data(sentry: Sentry, call: str) -> Dict[str, Any]:
    """The ``extra`` sent for the one log call: of the event, or of its breadcrumb."""
    if call == "error":
        return sentry.transport.events[0]["extra"]  # type: ignore[no-any-return]
    (crumb,) = [c for c in sentry.crumbs() if c.get("category") == LOGGER.name]
    return crumb["data"]  # type: ignore[no-any-return]


class _Marked:
    def __repr__(self) -> str:
        return HIDDEN


class _BrokenFields(tuple):  # type: ignore[type-arg]
    @property
    def _fields(self) -> Any:
        raise RuntimeError("no fields")


class _BrokenAsdict(tuple):  # type: ignore[type-arg]
    def _asdict(self) -> Any:
        raise RuntimeError("no dict")


@pytest.mark.parametrize("call", LOG_CALLS)
def test_a_raising_repr_processor_costs_only_its_value(sentry: Sentry, call: str) -> None:
    def processor(value: Any, hint: Any) -> Any:
        if type(value) is _Marked:
            raise RuntimeError("broken processor")
        return NotImplemented

    global_repr_processors.insert(0, processor)
    try:
        sentry.init()
        getattr(LOGGER, call)("order %s", 7, extra={"bad": {"o": _Marked()}, "good": KEPT})
        data = _data(sentry, call)
    finally:
        global_repr_processors.remove(processor)

    assert data == {"bad": {"o": BODY_REDACTED}, "good": KEPT}
    assert "order 7" in sentry.payload
    assert HIDDEN not in sentry.payload


@pytest.mark.parametrize("call", LOG_CALLS)
@pytest.mark.parametrize(
    "make",
    [
        lambda: _BrokenFields((HIDDEN,)),
        # Asked for its dict only by the check of an object the SDK does not walk.
        lambda: collections.deque([_BrokenAsdict((HIDDEN,))]),
    ],
    ids=["fields", "asdict"],
)
def test_a_broken_tuple_costs_only_its_value(sentry: Sentry, make: Any, call: str) -> None:
    sentry.init()

    getattr(LOGGER, call)("order %s", 7, extra={"bad": make(), "good": KEPT})

    assert _data(sentry, call)["good"] == KEPT
    assert "order 7" in sentry.payload
    assert HIDDEN not in sentry.payload


class _LeakyRepr(datetime.datetime):
    def __repr__(self) -> str:
        return HIDDEN

    __str__ = __repr__


class _EmailRepr(datetime.datetime):
    def __repr__(self) -> str:
        return EMAIL


class _MaskedWhen(datetime.datetime):
    def __sentry_repr__(self) -> str:
        return KEPT


class _BrokenTime(datetime.datetime):
    def astimezone(self, tz: Any = None) -> Any:
        raise RuntimeError("no time")

    def __repr__(self) -> str:
        return HIDDEN


@pytest.mark.parametrize("call", LOG_CALLS)
@pytest.mark.parametrize("cls", [_LeakyRepr, _EmailRepr, datetime.datetime])
def test_a_datetime_is_sent_as_the_sdk_sends_it(sentry: Sentry, cls: Any, call: str) -> None:
    when = cls(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
    sentry.init()

    getattr(LOGGER, call)("m", extra={"when": when, "nested": [when]})

    sent = "2026-01-02T03:04:05.000000Z"
    assert _data(sentry, call) == {"when": sent, "nested": [sent]}
    assert HIDDEN not in sentry.payload


@pytest.mark.parametrize("call", LOG_CALLS)
def test_a_datetime_sentry_repr_still_wins(sentry: Sentry, call: str) -> None:
    sentry.init()

    getattr(LOGGER, call)("m", extra={"when": _MaskedWhen(2026, 1, 2)})

    assert _data(sentry, call) == {"when": KEPT}


@pytest.mark.parametrize("call", LOG_CALLS)
def test_a_datetime_the_sdk_cannot_format_is_redacted(sentry: Sentry, call: str) -> None:
    sentry.init()

    getattr(LOGGER, call)("m", extra={"when": _BrokenTime(2026, 1, 2)})

    assert _data(sentry, call) == {"when": BODY_REDACTED}
    assert HIDDEN not in sentry.payload


# --- sentry-sdk drift ------------------------------------------------------------

_GONE = object()
DRIFT: List[Any] = [
    *(
        ("serializer", name, _GONE)
        for name in (
            "MAX_DATABAG_DEPTH",
            "MAX_DATABAG_BREADTH",
            "Memo",
            "global_repr_processors",
            "sequence_types",
        )
    ),
    ("utils", "format_timestamp", _GONE),
    ("serializer", "MAX_DATABAG_DEPTH", None),
    ("serializer", "MAX_DATABAG_BREADTH", "10"),
    ("serializer", "Memo", lambda required: None),
    ("serializer", "global_repr_processors", {}),
    ("serializer", "sequence_types", None),
    ("serializer", "sequence_types", ["list"]),
]


def _drift(monkeypatch: pytest.MonkeyPatch, module: str, name: str, value: Any) -> None:
    """Change what Observe Kit sees of a module; the SDK keeps the real one to send with."""
    real = {"serializer": serializer, "utils": utils}[module]
    fake = types.SimpleNamespace(**vars(real))
    if value is _GONE:
        delattr(fake, name)
    else:
        setattr(fake, name, value)
    attribute = {"serializer": "serializer", "utils": "sentry_utils"}[module]
    for ours in (log_objects, logs):
        monkeypatch.setattr(ours, attribute, fake, raising=False)


class _Warnings(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.WARNING)
        self.messages: List[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        if record.name == "observe_kit.sentry.sdk_drift":
            self.messages.append(record.getMessage())


@pytest.mark.parametrize(
    "module,name,value",
    DRIFT,
    ids=[f"{name}-{'missing' if value is _GONE else 'changed'}" for _, name, value in DRIFT],
)
def test_a_drifted_sdk_delivers_redacted_log_data(
    sentry: Sentry, monkeypatch: pytest.MonkeyPatch, module: str, name: str, value: Any
) -> None:
    monkeypatch.setattr(logs, "_drift_warned", False, raising=False)
    sentry.init()
    _drift(monkeypatch, module, name, value)
    warnings = _Warnings()
    logging.getLogger().addHandler(warnings)
    try:
        LOGGER.info("crumb %s", HIDDEN, extra={"o": HIDDEN})
        LOGGER.error("event %s", HIDDEN, extra={"o": [HIDDEN]})
        LOGGER.error("event %s", HIDDEN, extra={"o": HIDDEN})
    finally:
        logging.getLogger().removeHandler(warnings)
    sentry.send()

    first, second, flushed = sentry.transport.events
    for event in (first, second):
        assert event["logger"] == LOGGER.name
        assert event["level"] == "error"
        assert event["logentry"]["formatted"].startswith(BODY_REDACTED)
        assert not event.get("extra")
    crumbs = [c for c in flushed["breadcrumbs"]["values"] if c.get("category") == LOGGER.name]
    assert crumbs
    for crumb in crumbs:
        assert crumb["message"].startswith(BODY_REDACTED) and not crumb.get("data")
    assert HIDDEN not in sentry.payload
    # Warned once, naming the internal, and the warning stays out of Sentry.
    (warning,) = warnings.messages
    assert name in warning
    assert "observe_kit.sentry.sdk_drift" not in sentry.payload


def _serialized(value: Any, call: str) -> Any:
    """What the installed SDK sends for ``value`` as a log record's ``extra`` entry."""
    if call == "error":
        return serializer.serialize({"extra": {"o": value}})["extra"]["o"]
    event = {"breadcrumbs": {"values": [{"data": {"o": value}}]}}
    return serializer.serialize(event)["breadcrumbs"]["values"][0]["data"]["o"]


@pytest.mark.parametrize("call", LOG_CALLS)
def test_the_installed_sdk_still_behaves_as_assumed(call: str) -> None:
    """Fails when a new ``sentry-sdk`` changes what ``log_objects`` mirrors."""
    assert log_objects.sdk_drift() is None
    levels = log_objects.event_levels() if call == "error" else log_objects.breadcrumb_levels()

    class Hook:
        def __sentry_repr__(self) -> str:
            return "hook"

        def __repr__(self) -> str:
            return "repr"

    def nest(value: Any, times: int) -> Any:
        for _ in range(times):
            value = [value]
        return value

    # The nesting limit: ``__sentry_repr__`` down to it, ``repr`` from there on.
    assert _serialized(nest(Hook(), levels - 1), call) == nest("hook", levels - 1)
    assert _serialized(nest(Hook(), levels), call) == nest("repr", levels)
    # The breadth limit, for mappings and sequences.
    breadth = serializer.MAX_DATABAG_BREADTH
    assert len(_serialized(list(range(breadth + 1)), call)) == breadth
    assert len(_serialized({i: i for i in range(breadth + 1)}, call)) == breadth
    # What is walked, and what is sent by value.
    for cls in (tuple, list, set, frozenset):
        assert cls in serializer.sequence_types
        assert _serialized(cls([Hook()]), call) == ["hook"]
    when = _LeakyRepr(2026, 1, 2, tzinfo=UTC)
    assert _serialized(when, call) == utils.format_timestamp(when)
    assert _serialized(b"raw", call) == "raw"
    # Repr processors come first, and get these hints.
    hints: List[Any] = []

    def processor(value: Any, hint: Any) -> Any:
        if not isinstance(value, Hook):
            return NotImplemented
        hints.append(hint)
        return "processed"

    global_repr_processors.insert(0, processor)
    try:
        assert _serialized(Hook(), call) == "processed"
    finally:
        global_repr_processors.remove(processor)
    assert hints[0]["remaining_depth"] == levels
    assert isinstance(hints[0]["memo"], serializer.Memo)


# --- a name that cannot be shown -------------------------------------------------


class _Name(str):
    """A pair name that is not an exact ``str``, so hooks and processors see it."""


class _BrokenHookName(str):
    def __sentry_repr__(self) -> str:
        raise RuntimeError("no repr")


class _MaskingHookName(str):
    def __sentry_repr__(self) -> str:
        return "***"


class _NumberHookName(str):
    def __sentry_repr__(self) -> Any:
        return 5


class _Label(enum.Enum):
    PASSWORD = "password"

    def __repr__(self) -> str:
        return "label"


class _HookedPair(list):  # type: ignore[type-arg]
    def __sentry_repr__(self) -> str:
        return "pair"


class _UnprintableKey:
    def __str__(self) -> str:
        raise RuntimeError("no str")

    def __repr__(self) -> str:
        return KEPT


class _BrokenPair(list):  # type: ignore[type-arg]
    def __sentry_repr__(self) -> str:
        raise RuntimeError("no repr")


NAME_CASES: Dict[str, Any] = {
    "processor": lambda: [[_Name("password"), HIDDEN]],
    "broken_hook": lambda: [[_BrokenHookName("password"), HIDDEN]],
    "masking_hook": lambda: [[_MaskingHookName("password"), HIDDEN]],
    "number_hook": lambda: [[_NumberHookName("password"), HIDDEN]],
    "tuple_pair": lambda: ((_BrokenHookName("password"), HIDDEN),),
    "lone_pair": lambda: [_Name("password"), HIDDEN],
    "query_string": lambda: [[_Name("QUERY_STRING"), "token=" + HIDDEN]],
    # The other pairs must still be read as pairs.
    "sibling_of_bad_name": lambda: [["password", HIDDEN], [_NumberHookName("a"), 1]],
    "sibling_of_bad_pair": lambda: [["password", HIDDEN], _BrokenPair(["a", 1])],
    "sibling_of_bad_tuple": lambda: [["password", HIDDEN], _BrokenFields(("a", 1))],
    "enum_name": lambda: [[_Label.PASSWORD, HIDDEN]],
    "lazy_name": lambda: [[gettext_lazy("password"), HIDDEN]],
    "sibling_of_hooked_pair": lambda: [["password", HIDDEN], _HookedPair(["a", 1])],
    "dict_key": lambda: {_UnprintableKey(): HIDDEN},
    "namedtuple_field": lambda: collections.namedtuple("_Row", "password")(HIDDEN),
}


@pytest.mark.parametrize("call", LOG_CALLS)
@pytest.mark.parametrize("kind", NAME_CASES)
def test_a_value_whose_name_cannot_be_shown_is_redacted(
    sentry: Sentry, kind: str, call: str
) -> None:
    def processor(value: Any, hint: Any) -> Any:
        if type(value) is _Name:
            raise RuntimeError("broken processor")
        return NotImplemented

    global_repr_processors.insert(0, processor)
    try:
        sentry.init()
        getattr(LOGGER, call)("m", extra={"form": NAME_CASES[kind](), "good": KEPT})
        data = _data(sentry, call)
    finally:
        global_repr_processors.remove(processor)

    assert data["good"] == KEPT
    assert HIDDEN not in sentry.payload


@pytest.mark.parametrize("call", LOG_CALLS)
def test_a_pair_name_that_is_shown_keeps_its_value(sentry: Sentry, call: str) -> None:
    sentry.init()

    pairs = [[_Name("colour"), KEPT], ["size", 2]]
    getattr(LOGGER, call)("m", extra={"o": pairs})

    assert _data(sentry, call) == {"o": [["colour", KEPT], ["size", 2]]}
