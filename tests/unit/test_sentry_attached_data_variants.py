"""The item after a credential name in an attached list is redacted."""

import json
from typing import Any, Callable, Dict, List

import pytest
import sentry_sdk

from observe_kit.pii_rules import PiiLevel
from observe_kit.sentry.config import _names_a_credential, scrub_event
from tests.unit.test_sentry_app_data_credentials import _capture

SECRET = "hunter2-RAW"
KEEP = "keep-me"
NAMES = ["password", "token", "authorization", "cookie", "x-api-key", "Stripe-Signature"]

SHAPES: Dict[str, Callable[[str], Any]] = {
    "variant-a": lambda n: {n: SECRET, "sib": KEEP},
    "variant-b": lambda n: [[n, SECRET], ["k", KEEP]],
    "variant-c": lambda n: ((n, SECRET), ("k", KEEP)),
    "variant-d": lambda n: [[n, SECRET], "junk", ["k", KEEP]],
    "variant-e": lambda n: [n, SECRET],
    "variant-f": lambda n: ["a", n, SECRET, KEEP],
    "variant-g": lambda n: {(n, SECRET), ("k", KEEP)},
    "variant-h": lambda n: frozenset({(n, SECRET), ("k", KEEP)}),
}
# (event builder, attach through the SDK)
PLACES: Dict[str, Callable[[Any], Dict[str, Any]]] = {
    "slot": lambda v: {"extra": {"form": v}},
    "free": lambda v: {"extra": {"other": v}},
    "context": lambda v: {"contexts": {"c": {"other": v}}},
    "breadcrumb": lambda v: {"breadcrumbs": {"values": [{"data": {"other": v}}]}},
    "body": lambda v: {"request": {"data": v}},
}


def _attach(place: str, value: Any) -> Callable[[Any], None]:
    if place in ("slot", "free"):
        key = "form" if place == "slot" else "other"
        return lambda s: s.set_extra(key, value)
    if place == "context":
        return lambda s: s.set_context("c", {"other": value})
    return lambda s: sentry_sdk.add_breadcrumb(category="x", data={"other": value})


def _check(shape: str, out: Any) -> None:
    text = json.dumps(out, default=str)
    assert SECRET not in text
    if shape not in ("variant-e",):
        assert KEEP in text


@pytest.mark.parametrize("name", NAMES)
@pytest.mark.parametrize("shape", SHAPES)
@pytest.mark.parametrize("place", PLACES)
def test_credential_redaction_variants_a(place: str, shape: str, name: str) -> None:
    # A request body reaches the scrubber as JSON or form data.
    if place == "body" and shape in ("variant-g", "variant-h"):
        return
    event = PLACES[place](SHAPES[shape](name))
    out = scrub_event(event, level=PiiLevel.BASIC)
    _check(shape, out)
    assert scrub_event(out, level=PiiLevel.BASIC) == out


@pytest.mark.parametrize("name", ["password", "x-api-key"])
@pytest.mark.parametrize("shape", SHAPES)
@pytest.mark.parametrize("place", ["slot", "free", "context", "breadcrumb"])
def test_attached_data_through_the_sdk_variants(place: str, shape: str, name: str) -> None:
    (sent,) = _capture(_attach(place, SHAPES[shape](name)))
    _check(shape, sent)


@pytest.mark.parametrize(
    "value",
    [["alpha", "beta"], ["a", "password"], ["password", ""], ["password", None], ["password"]],
)
def test_list_items_without_a_name_are_unchanged(value: List[Any]) -> None:
    out = scrub_event({"extra": {"other": value}}, level=PiiLevel.BASIC)
    assert out["extra"]["other"] == value


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (["password", "username"], ["password", "[Filtered]"]),
        (("password1", "password2"), ["password1", "[Filtered]"]),
        (["token", ["x"]], ["token", "[Filtered]"]),
        (["token", {"a": 1}], ["token", "[Filtered]"]),
        (["authorization", "GET"], ["authorization", "[Filtered]"]),
    ],
)
def test_list_following_a_name_is_redacted(value: Any, expected: Any) -> None:
    out = scrub_event({"extra": {"other": value}}, level=PiiLevel.BASIC)
    assert out["extra"]["other"] == expected


@pytest.mark.parametrize("name", [b"password", bytearray(b"token"), "Password", "b'secret'"])
def test_credential_names_in_other_spellings(name: Any) -> None:
    out = scrub_event({"extra": {"other": [name, SECRET, KEEP]}}, level=PiiLevel.BASIC)
    assert out["extra"]["other"][1:] == ["[Filtered]", KEEP]


def test_consecutive_names_are_each_decided_on_the_original_items() -> None:
    event = {"extra": {"other": ["password", "token", SECRET, KEEP]}}
    out = scrub_event(event, level=PiiLevel.BASIC)
    assert out["extra"]["other"] == ["password", "[Filtered]", "[Filtered]", KEEP]
    assert scrub_event(out, level=PiiLevel.BASIC) == out


def test_the_callers_objects_are_not_changed() -> None:
    inner = ["token", SECRET]
    value = ["password", inner, ["k", KEEP]]
    event = {"extra": {"other": value}}
    scrub_event(event, level=PiiLevel.BASIC)
    assert value == ["password", ["token", SECRET], ["k", KEEP]]
    assert inner == ["token", SECRET]


def test_operator_hash_rule_on_a_slot_list_applies_once() -> None:
    event = {"extra": {"form": [["password", "x"], ["k", KEEP]]}}
    out = scrub_event(
        event, None, PiiLevel.SENSITIVE, hash_salt="pepper", extra_hash=frozenset({"password"})
    )
    value = out["extra"]["form"][0][1]
    assert isinstance(value, str) and len(value) == 64
    assert out["extra"]["form"][1] == ["k", KEEP]


@pytest.mark.parametrize(
    "rules",
    [
        {"extra_drop": frozenset({"password"})},
        {"extra_mask": frozenset({"password"})},
        {"extra_hash": frozenset({"password"})},
    ],
)
def test_operator_rules_do_not_apply_to_the_item_after_a_name_in_a_list(
    rules: Dict[str, Any],
) -> None:
    event = {"extra": {"other": ["a", "password", SECRET]}}
    out = scrub_event(event, None, PiiLevel.SENSITIVE, hash_salt="pepper", **rules)
    assert out["extra"]["other"] == ["a", "password", "[Filtered]"]


class _Unequal:
    def __eq__(self, other: object) -> bool:
        raise ValueError("not comparable")

    __hash__ = None  # type: ignore[assignment]


def test_an_item_that_cannot_be_compared_after_a_name_does_not_raise() -> None:
    item = _Unequal()
    out = scrub_event({"extra": {"other": ["password", item]}}, level=PiiLevel.BASIC)
    assert out["extra"]["other"][0] == "password"


def test_an_empty_bytes_item_after_a_name_is_redacted() -> None:
    out = scrub_event({"extra": {"other": ["password", b""]}}, level=PiiLevel.BASIC)
    assert out["extra"]["other"] == ["password", "[Filtered]"]


class _NoLower(str):
    def lower(self) -> str:
        raise RuntimeError("lower")


def test_long_items_are_not_examined_as_names() -> None:
    assert _names_a_credential(_NoLower("x" * 65)) is False
    with pytest.raises(RuntimeError):
        _names_a_credential(_NoLower("x" * 64))
