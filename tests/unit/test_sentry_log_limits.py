"""Within the SDK's serialization limits, plain ``sentry-sdk`` is the oracle.

The SDK stops calling representation hooks at a nesting limit (one level sooner in
breadcrumbs than in events) and sends only the first entries of each container.
Each value is logged through plain ``sentry_sdk.init()`` and through
``init_sentry()``: the second must show no marker that the first did not.
"""

from typing import Any, Callable, Dict, Iterator, List, Set

import pytest
import sentry_sdk
from sentry_sdk.integrations.logging import LoggingIntegration
from sentry_sdk.serializer import global_repr_processors

from .test_sentry_log_records import LOGGER, Sentry, sentry

__all__ = ["sentry"]  # the imported fixture

# Assembled at runtime: the SDK also sends the source lines around each frame.
BY_REPR = "zzq" + "byrepr"
BY_HOOK = "zzq" + "byhook"
BY_STR = "zzq" + "bystr"
BEYOND = "zzq" + "beyond"
MARKERS = (BY_REPR, BY_HOOK, BY_STR, BEYOND)


class _Leaf:
    def __str__(self) -> str:
        return BY_STR


class HookShowsMore(_Leaf):
    def __sentry_repr__(self) -> str:
        return BY_HOOK

    def __repr__(self) -> str:
        return "<masked>"


class ReprShowsMore(_Leaf):
    def __sentry_repr__(self) -> str:
        return "<masked>"

    def __repr__(self) -> str:
        return BY_REPR


class ProcessorShowsMore(_Leaf):
    def __repr__(self) -> str:
        return "<masked>"


class ProcessorMasks(_Leaf):
    def __repr__(self) -> str:
        return BY_REPR


class NumberWithHook(int):
    def __sentry_repr__(self) -> str:
        return BY_HOOK


class FloatWithHook(float):
    def __sentry_repr__(self) -> str:
        return BY_HOOK


class _Unserializable:
    def __init__(self) -> None:
        self.shown = BY_STR

    def __str__(self) -> str:
        return BY_STR


class HookReturnsObjects:
    def __sentry_repr__(self) -> Any:
        return [_Unserializable()]

    def __repr__(self) -> str:
        return "<masked>"


class HookedDict(dict):  # type: ignore[type-arg]
    def __sentry_repr__(self) -> str:
        return BY_HOOK

    def __repr__(self) -> str:
        return "<masked>"


class MaskedDict(dict):  # type: ignore[type-arg]
    def __repr__(self) -> str:
        return "<masked>"


class MaskedList(list):  # type: ignore[type-arg]
    def __repr__(self) -> str:
        return "<masked>"


LEAVES: Dict[str, Callable[[], Any]] = {
    "hook_shows_more": HookShowsMore,
    "repr_shows_more": ReprShowsMore,
    "processor_shows_more": ProcessorShowsMore,
    "processor_masks": ProcessorMasks,
    "int_with_hook": NumberWithHook,
    "float_with_hook": FloatWithHook,
    "hook_returns_objects": HookReturnsObjects,
    "hooked_dict": HookedDict,
    "masked_dict": lambda: MaskedDict(o=BY_STR + BY_HOOK),
    "dict_of_hooks": lambda: {"o": HookShowsMore(), "password": "x"},
}
WRAPS: Dict[str, Callable[[Any], Any]] = {
    "dict": lambda value: {"n": value},
    "list": lambda value: [value],
    "tuple": lambda value: (value,),
    "masked_dict": lambda value: MaskedDict(n=value),
    "masked_list": lambda value: MaskedList([value]),
    "pairs": lambda value: [["n", value]],
}


def _nest(value: Any, wrap: str, depth: int) -> Any:
    for _ in range(depth):
        value = WRAPS[wrap](value)
    return value


@pytest.fixture(autouse=True)
def _processor() -> Iterator[None]:
    def processor(value: Any, hint: Any) -> Any:
        if type(value) is ProcessorShowsMore:
            return BY_HOOK
        return "<masked>" if type(value) is ProcessorMasks else NotImplemented

    global_repr_processors.append(processor)
    try:
        yield
    finally:
        global_repr_processors.remove(processor)


def _shown(payload: str) -> Set[str]:
    return {marker for marker in MARKERS if marker in payload}


def _plain_sdk(sentry: Sentry, log_it: Callable[[Any], None], call: str) -> str:
    before = len(sentry.transport.envelopes)
    sentry_sdk.get_isolation_scope().clear_breadcrumbs()
    sentry_sdk.init(
        "https://k@sentry.invalid/1",
        transport=sentry.transport,
        include_local_variables=False,
        default_integrations=False,
        auto_enabling_integrations=False,
        integrations=[LoggingIntegration()],
    )
    try:
        log_it(getattr(LOGGER, call))
        sentry_sdk.capture_message("flush crumbs")
    except TypeError:  # a hook returned objects: the SDK cannot send that envelope
        pass
    return "".join(sentry.transport.envelopes[before:])


def _observe_kit(sentry: Sentry, log_it: Callable[[Any], None], call: str) -> str:
    sentry_sdk.get_isolation_scope().clear_breadcrumbs()
    sentry.init()
    before = len(sentry.transport.envelopes)
    log_it(getattr(LOGGER, call))
    sentry_sdk.capture_message("flush crumbs")
    return "".join(sentry.transport.envelopes[before:])


def _assert_no_more_than_plain(sentry: Sentry, log_it: Callable[[Any], None]) -> None:
    for call in ("error", "info"):  # an event, and a breadcrumb on the next event
        plain = _shown(_plain_sdk(sentry, log_it, call))
        ours = _shown(_observe_kit(sentry, log_it, call))
        assert ours <= plain, f"{call}: {sorted(ours - plain)} only sent by init_sentry()"


@pytest.mark.parametrize("depth", range(0, 11))
@pytest.mark.parametrize("wrap", WRAPS)
@pytest.mark.parametrize("leaf", LEAVES)
def test_nested_extra_shows_no_more_than_the_plain_sdk(
    sentry: Sentry, leaf: str, wrap: str, depth: int
) -> None:
    value = _nest(LEAVES[leaf](), wrap, depth)

    _assert_no_more_than_plain(sentry, lambda log: log("m", extra={"o": value}))


@pytest.mark.parametrize("depth", range(0, 11, 2))
@pytest.mark.parametrize("leaf", ["hook_shows_more", "processor_shows_more", "int_with_hook"])
def test_arguments_call_no_hooks(sentry: Sentry, leaf: str, depth: int) -> None:
    value = _nest({"password": "x", "o": LEAVES[leaf]()}, "dict", depth)

    _assert_no_more_than_plain(sentry, lambda log: log("m %r %d", value, 1))


def _many(first: str) -> List[Any]:
    """A protected entry, nine fillers, then one the SDK's breadth limit cuts off."""
    return [(first, "x"), *((f"k{i}", i) for i in range(9)), ("late", BEYOND)]


class _SameText(str):
    """Distinct keys that print alike."""

    def __str__(self) -> str:
        return "first second"


BROAD: Dict[str, Callable[[], Any]] = {
    # ``authorization`` is dropped by a field rule: later entries must not move up.
    "mapping": lambda: dict(_many("authorization")),
    "pair_list": lambda: [list(pair) for pair in _many("authorization")],
    "list": lambda: [*range(10), BEYOND],
    "masked_mapping": lambda: MaskedDict(_many("authorization")),
    "colliding_keys": lambda: {_SameText("first"): BEYOND, _SameText("second"): "kept"},
    "colliding_with_text": lambda: {1: BEYOND, "1": "kept"},
}


@pytest.mark.parametrize("depth", range(0, 4))
@pytest.mark.parametrize("shape", BROAD)
def test_entries_the_sdk_cuts_off_stay_cut_off(sentry: Sentry, shape: str, depth: int) -> None:
    value = _nest(BROAD[shape](), "dict", depth)

    _assert_no_more_than_plain(sentry, lambda log: log("m", extra={"o": value}))


def test_extra_attributes_the_sdk_cuts_off_stay_cut_off(sentry: Sentry) -> None:
    extra = dict(_many("authorization"))

    _assert_no_more_than_plain(sentry, lambda log: log("m", extra=extra))


def test_hooks_run_to_the_same_depth_as_in_the_plain_sdk(sentry: Sentry) -> None:
    # One level further in events than in breadcrumbs.
    for depth in range(0, 7):
        value = _nest(HookShowsMore(), "dict", depth)
        for call in ("error", "info"):
            log_it = lambda log, value=value: log("m", extra={"o": value})  # noqa: E731
            plain = _plain_sdk(sentry, log_it, call)
            ours = _observe_kit(sentry, log_it, call)
            assert (BY_HOOK in ours) == (BY_HOOK in plain), (depth, call)
