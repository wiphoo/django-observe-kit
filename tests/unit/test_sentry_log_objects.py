"""For Sentry, cleaning a log record never reveals more of an object than the SDK did.

The SDK renders an object it does not walk with ``__sentry_repr__`` or ``repr()``,
and ``%`` formatting uses what the template asks for: neither reads dataclass
fields or the items behind a custom ``repr``. Goes through ``init_sentry()`` and
the real SDK logging integration, and asserts on the serialized envelopes.
"""

import collections
import collections.abc
import dataclasses
import enum
import logging
from typing import Any, Callable, Dict, Iterator, List

import pytest
from django.contrib.contenttypes.models import ContentType
from django.db.models.query import QuerySet
from django.http import QueryDict
from sentry_sdk.serializer import global_repr_processors

from observe_kit import log_sanitize

from .test_sentry_log_records import EMAIL, LOGGER, NAME, Sentry, sentry

__all__ = ["sentry"]  # the imported fixture

# Assembled at runtime: the SDK also sends the source lines around each frame.
HIDDEN = "zzq" + "hidden"
PRIVATE = "zzq" + "private"
SHOWN = "zzq" + "shown"
MASKED = "<masked>"


def _masked(self: Any) -> str:
    return MASKED


@dataclasses.dataclass(repr=False)
class Masked:
    key: str = HIDDEN
    __repr__ = _masked


@dataclasses.dataclass(repr=False)
class MaskedWithPassword:
    password: str = PRIVATE
    other: str = HIDDEN
    __repr__ = _masked


class StrShowsMore:
    __repr__ = _masked

    def __str__(self) -> str:
        return HIDDEN


class SentryRepr:
    def __sentry_repr__(self) -> str:
        return MASKED

    def __repr__(self) -> str:
        return HIDDEN


class MaskedDict(dict):  # type: ignore[type-arg]
    __repr__ = _masked


class MaskedMapping(collections.abc.Mapping):  # type: ignore[type-arg]
    def __init__(self, **items: Any) -> None:
        self.entries = items

    def __getitem__(self, key: str) -> Any:
        return self.entries[key]

    def __iter__(self) -> Iterator[str]:
        return iter(self.entries)

    def __len__(self) -> int:
        return len(self.entries)

    __repr__ = _masked


class MaskedSequence(collections.abc.Sequence):  # type: ignore[type-arg]
    def __init__(self, *items: Any) -> None:
        self.entries = items

    def __getitem__(self, index: Any) -> Any:
        return self.entries[index]

    def __len__(self) -> int:
        return len(self.entries)

    __repr__ = _masked


class MaskedList(list):  # type: ignore[type-arg]
    __repr__ = _masked


_Pair = collections.namedtuple("_Pair", "password other")


class LyingNamedTuple(_Pair):
    __repr__ = _masked

    def _asdict(self) -> Any:
        return {"added": HIDDEN}


class Colour(enum.Enum):
    RED = HIDDEN
    __repr__ = _masked


class Key(enum.Enum):
    A = HIDDEN
    B = "password"


class MaskedStrKey(str):
    def __str__(self) -> str:
        return "k"

    __repr__ = __str__


class MaskedError(Exception):
    __repr__ = _masked

    def __str__(self) -> str:
        return HIDDEN


Wrap = dataclasses.make_dataclass("Wrap", ["o"])

# Objects whose ``repr`` shows none of the markers.
OPAQUE: Dict[str, Callable[[], Any]] = {
    "dataclass": Masked,
    "dataclass_password": MaskedWithPassword,
    "str_shows_more": StrShowsMore,
    "enum": lambda: Colour.RED,
    "exception": MaskedError,
    "memoryview": lambda: memoryview(HIDDEN.encode()),
    "sequence": lambda: MaskedSequence(HIDDEN),
    "sequence_password": lambda: MaskedSequence({"password": PRIVATE}, HIDDEN),
    "in_a_dict": lambda: {"password": PRIVATE, "o": Masked()},
    "str_shows_more_in_a_dict": lambda: {"password": PRIVATE, "o": StrShowsMore()},
    "in_a_dataclass": lambda: Wrap(Masked()),
    "str_key": lambda: {MaskedStrKey(HIDDEN): 1},
}
# Containers the SDK walked in ``extra`` but showed by ``repr`` in formatted text.
MASKED_CONTAINERS: Dict[str, Callable[[], Any]] = {
    "dict": lambda: MaskedDict(o=HIDDEN),
    "dict_password": lambda: MaskedDict(password=PRIVATE, o=HIDDEN),
    "mapping_password": lambda: MaskedMapping(password=PRIVATE, o=HIDDEN),
    "list_password": lambda: MaskedList([{"password": PRIVATE}, HIDDEN]),
    "namedtuple_password": lambda: LyingNamedTuple(PRIVATE, HIDDEN),
    "in_a_dict": lambda: {"password": PRIVATE, "o": MaskedDict(o=HIDDEN)},
}


def _formatted(value: Any, log: Callable[..., None]) -> None:
    log("m %s", value)


def _formatted_nested(value: Any, log: Callable[..., None]) -> None:
    log("m %s %d", {"w": [value]}, 1)


def _formatted_repr(value: Any, log: Callable[..., None]) -> None:
    log("m %r %d", value, 1)


def _formatted_by_name(value: Any, log: Callable[..., None]) -> None:
    log("m %(v)r", {"v": value})


def _extra(value: Any, log: Callable[..., None]) -> None:
    log("m", extra={"o": value})


def _extra_nested(value: Any, log: Callable[..., None]) -> None:
    log("m", extra={"o": {"w": [value]}})


def _extra_deep(value: Any, log: Callable[..., None]) -> None:
    log("m", extra={"o": {"a": {"b": {"c": value}}}})


BY_REPR = [_formatted_repr, _formatted_by_name]
EXTRA = [_extra, _extra_nested, _extra_deep]
LOG_CALLS = ["error", "info"]  # an event, and a breadcrumb on the next event


def _at_depth_limit(call: str) -> Callable[[Any, Callable[..., None]], None]:
    """Nest to where the SDK sends ``repr()``: one level further in an event."""
    if call == "info":
        return _extra_deep
    return lambda value, log: _extra_deep({"e": value}, log)


def _send(sentry: Sentry, shape: Any, value: Any, call: str) -> str:
    sentry.init()
    shape(value, getattr(LOGGER, call))
    sentry.send()
    return sentry.payload


def _assert_hidden(payload: str) -> None:
    for marker in (HIDDEN, PRIVATE, ", ".join(map(str, HIDDEN.encode()))):
        assert marker not in payload, f"{marker!r} reached Sentry: {payload}"


@pytest.mark.parametrize("call", LOG_CALLS)
@pytest.mark.parametrize("shape", BY_REPR + EXTRA)
@pytest.mark.parametrize("kind", OPAQUE)
def test_opaque_objects_show_no_more_than_their_repr(
    sentry: Sentry, kind: str, shape: Any, call: str
) -> None:
    _assert_hidden(_send(sentry, shape, OPAQUE[kind](), call))


@pytest.mark.parametrize("call", LOG_CALLS)
@pytest.mark.parametrize("shape", [_formatted, _formatted_nested])
@pytest.mark.parametrize("kind", ["dataclass_password", "in_a_dict", "sequence_password"])
def test_opaque_objects_formatted_as_text_show_no_more_than_before(
    sentry: Sentry, kind: str, shape: Any, call: str
) -> None:
    _assert_hidden(_send(sentry, shape, OPAQUE[kind](), call))


@pytest.mark.parametrize("call", LOG_CALLS)
@pytest.mark.parametrize("shape", [_formatted, _formatted_nested, *BY_REPR])
@pytest.mark.parametrize("kind", MASKED_CONTAINERS)
def test_formatting_keeps_a_container_masked(
    sentry: Sentry, kind: str, shape: Any, call: str
) -> None:
    _assert_hidden(_send(sentry, shape, MASKED_CONTAINERS[kind](), call))


@pytest.mark.parametrize("call", LOG_CALLS)
@pytest.mark.parametrize("kind", [*MASKED_CONTAINERS, "dataclass_password"])
def test_a_message_object_stays_masked(sentry: Sentry, kind: str, call: str) -> None:
    value = {**MASKED_CONTAINERS, **OPAQUE}[kind]()

    sentry.init()
    getattr(LOGGER, call)(value)
    sentry.send()

    _assert_hidden(sentry.payload)


@pytest.mark.parametrize("call", LOG_CALLS)
@pytest.mark.parametrize("shape", [_extra, _extra_nested])
def test_sentry_repr_is_honoured(sentry: Sentry, shape: Any, call: str) -> None:
    payload = _send(sentry, shape, SentryRepr(), call)

    _assert_hidden(payload)
    assert MASKED in payload


@pytest.mark.parametrize("call", LOG_CALLS)
def test_a_masking_dict_at_the_sdk_depth_limit_stays_masked(sentry: Sentry, call: str) -> None:
    _assert_hidden(_send(sentry, _at_depth_limit(call), MaskedDict(o=HIDDEN), call))


@pytest.mark.parametrize("call", LOG_CALLS)
def test_a_key_at_the_sdk_depth_limit_is_shown_by_repr(sentry: Sentry, call: str) -> None:
    _assert_hidden(_send(sentry, _at_depth_limit(call), {_Reviewed(): 1}, call))


class _Reviewed:
    """The reviewer's shape: ``repr`` masks, ``str`` does not."""

    def __repr__(self) -> str:
        return "Obj(***)"

    def __str__(self) -> str:
        return f"Obj({HIDDEN})"


@pytest.mark.parametrize("call", LOG_CALLS)
@pytest.mark.parametrize(
    "log_it",
    [
        lambda log: log("v=%r", _Reviewed()),
        lambda log: log("x", extra={"o": _Reviewed()}),
        lambda log: log("v=%s", {"o": _Reviewed()}),
        lambda log: log("v=%s %s", [_Reviewed()], 1),
    ],
    ids=["arg_r", "extra", "dict_arg", "list_arg"],
)
def test_only_what_plain_sentry_sdk_would_show(sentry: Sentry, log_it: Any, call: str) -> None:
    # ``"%s" % obj`` calls ``str()``; plain sentry-sdk sends that too. These do not.
    sentry.init()
    log_it(getattr(LOGGER, call))
    sentry.send()

    _assert_hidden(sentry.payload)


class _SentryReprData:
    def __sentry_repr__(self) -> Any:
        return {"password": PRIVATE, "shown": SHOWN}


@pytest.mark.parametrize("call", LOG_CALLS)
def test_rules_apply_to_what_sentry_repr_returns(sentry: Sentry, call: str) -> None:
    payload = _send(sentry, _extra, _SentryReprData(), call)

    _assert_hidden(payload)
    assert SHOWN in payload


class _Number(enum.IntEnum):
    SEVEN = 7


class _Text(str):
    __repr__ = _masked


@pytest.mark.parametrize("call", LOG_CALLS)
def test_values_the_sdk_sends_by_value_are_unchanged(sentry: Sentry, call: str) -> None:
    value = [_Number.SEVEN, _Text(SHOWN), bytearray(b"raw"), 1.5]

    payload = _send(sentry, _extra, value, call)

    assert f'[7,"{SHOWN}","raw",1.5]' in payload


@pytest.mark.parametrize("call", LOG_CALLS)
@pytest.mark.parametrize("shape", [_extra, _formatted])
def test_an_oversized_object_is_redacted_whole(sentry: Sentry, shape: Any, call: str) -> None:
    # Past the node budget the contents cannot be checked, so nothing is sent.
    big = MaskedSequence(*range(log_sanitize._MAX_NODES), PRIVATE)
    big.__class__ = type("Listing", (MaskedSequence,), {"__repr__": lambda self: HIDDEN})

    _assert_hidden(_send(sentry, shape, big, call))


@pytest.mark.parametrize("call", LOG_CALLS)
@pytest.mark.parametrize("value", [{Key.A: 1}, {Key.B: PRIVATE}], ids=["value", "protected"])
def test_enum_keys_show_neither_their_value_nor_a_protected_entry(
    sentry: Sentry, value: Any, call: str
) -> None:
    _assert_hidden(_send(sentry, _extra, value, call))


@pytest.mark.parametrize(
    "args",
    [
        (Masked(),),
        (StrShowsMore(),),
        (MaskedDict(o=HIDDEN),),
        ([MaskedList()],),
        (b"bytes",),
        (QueryDict("a=1&a=2"),),
        ({"w": Masked()},),
        (collections.OrderedDict(a=1),),
        (Colour.RED,),
        ({1: 2},),
    ],
)
def test_params_are_sent_only_for_plain_json_values(sentry: Sentry, args: Any) -> None:
    sentry.init()

    LOGGER.error("m %r", *args)

    (event,) = sentry.transport.events
    assert "params" not in event["logentry"]
    _assert_hidden(sentry.payload)


def test_plain_json_params_are_kept(sentry: Sentry) -> None:
    sentry.init()

    LOGGER.error("m %s %s %s %s %s", "a", 1, 1.5, None, [True, {"k": ("v",)}])

    params = sentry.transport.events[0]["logentry"]["params"]
    assert params == ["a", 1, 1.5, None, [True, {"k": ["v"]}]]


@pytest.mark.parametrize("call", LOG_CALLS)
def test_a_harmless_repr_is_sent(sentry: Sentry, call: str) -> None:
    @dataclasses.dataclass
    class Order:
        item: str = SHOWN

    payload = _send(sentry, _extra, Order(), call)

    assert f"Order(item='{SHOWN}')" in payload


@pytest.mark.parametrize("call", LOG_CALLS)
def test_an_email_in_a_repr_is_not_sent(sentry: Sentry, call: str) -> None:
    @dataclasses.dataclass
    class Customer:
        contact: str = EMAIL

    for shape in (_extra, _formatted):
        assert EMAIL not in _send(sentry, shape, Customer(), call)


@pytest.mark.parametrize("call", LOG_CALLS)
@pytest.mark.parametrize("shape", [_extra, _formatted])
def test_an_object_with_protected_data_is_redacted_whole(
    sentry: Sentry, shape: Any, call: str
) -> None:
    _assert_hidden(_send(sentry, shape, MaskedWithPassword(), call))

    assert log_sanitize.BODY_REDACTED in sentry.payload


class _BrokenRepr:
    def __repr__(self) -> str:
        raise RuntimeError("no repr")

    def __str__(self) -> str:
        return HIDDEN


class _LoggingRepr:
    def __repr__(self) -> str:
        logging.getLogger(NAME).error("inside %s", "repr")
        return MASKED


class _RecursingRepr:
    def __repr__(self) -> str:
        return repr(self)


class _BrokenSentryRepr:
    def __sentry_repr__(self) -> str:
        raise RuntimeError("no repr")

    def __repr__(self) -> str:
        return HIDDEN


@pytest.mark.parametrize("call", LOG_CALLS)
@pytest.mark.parametrize("cls", [_BrokenRepr, _LoggingRepr, _RecursingRepr, _BrokenSentryRepr])
def test_hostile_reprs_are_safe_in_extra(sentry: Sentry, cls: type, call: str) -> None:
    _assert_hidden(_send(sentry, _extra, cls(), call))


@pytest.mark.parametrize("call", LOG_CALLS)
@pytest.mark.parametrize("shape", [_extra, _formatted])
def test_cycles_terminate(sentry: Sentry, shape: Any, call: str) -> None:
    cycle: Dict[str, Any] = {"password": PRIVATE}
    cycle["self"] = cycle
    masked = MaskedDict(password=PRIVATE)
    masked["self"] = masked

    for value in (cycle, masked):
        _assert_hidden(_send(sentry, shape, value, call))


@pytest.mark.parametrize("call", LOG_CALLS)
@pytest.mark.parametrize("shape", [_extra, _extra_nested])
def test_lazy_querysets_in_extra_are_not_evaluated(sentry: Sentry, shape: Any, call: str) -> None:
    # Stands in for the processor ``DjangoIntegration`` registers (the fixture
    # leaves that integration out). No database is allowed here either.
    def processor(value: Any, hint: Any) -> Any:
        return "<lazy queryset>" if value is queryset else NotImplemented

    queryset = ContentType.objects.all()
    global_repr_processors.append(processor)
    try:
        payload = _send(sentry, shape, queryset, call)
    finally:
        global_repr_processors.remove(processor)

    assert queryset._result_cache is None
    # The SDK's own processor answers first once any test has set up ``DjangoIntegration``.
    assert "<lazy queryset>" in payload or "<QuerySet from " in payload


@pytest.mark.parametrize("call", LOG_CALLS)
def test_a_lazy_queryset_inside_an_object_is_not_evaluated(
    sentry: Sentry, call: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # ``str()`` / ``repr()`` of a QuerySet iterate it. Checking an object must not.
    evaluated: List[int] = []

    def iterate(self: Any) -> Iterator[Any]:
        evaluated.append(1)
        return iter(())

    monkeypatch.setattr(QuerySet, "__iter__", iterate)

    _send(sentry, _extra, Wrap(ContentType.objects.all()), call)

    assert not evaluated
    assert log_sanitize.BODY_REDACTED in sentry.payload


@pytest.mark.parametrize("call", LOG_CALLS)
@pytest.mark.parametrize("shape", [_extra, _formatted])
def test_rendering_does_not_mutate_application_objects(
    sentry: Sentry, shape: Any, call: str
) -> None:
    inner = Masked()
    value = MaskedDict(password=PRIVATE, o=[inner])

    _send(sentry, shape, value, call)

    assert dict(value) == {"password": PRIVATE, "o": [inner]}
    assert value["o"][0] is inner and inner.key == HIDDEN


@pytest.mark.parametrize("call", LOG_CALLS)
@pytest.mark.parametrize("shape", [_extra, _extra_nested])
def test_what_a_repr_processor_returns_does_not_skip_the_redaction_check(
    sentry: Sentry, shape: Any, call: str
) -> None:
    @dataclasses.dataclass
    class Credentials:
        password: str = PRIVATE

    def processor(value: Any, hint: Any) -> Any:
        return repr(value) if type(value) is Credentials else NotImplemented

    global_repr_processors.append(processor)
    try:
        payload = _send(sentry, shape, Credentials(), call)
    finally:
        global_repr_processors.remove(processor)

    _assert_hidden(payload)
    assert log_sanitize.BODY_REDACTED in payload
