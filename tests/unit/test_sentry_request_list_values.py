"""Field rules for list, tuple and dict values in ``request.headers`` and ``request.env``."""

from __future__ import annotations

import json
from typing import Any, Callable

import pytest

from observe_kit.pii_rules import PiiLevel
from observe_kit.sentry.config import scrub_event

LEVELS = [PiiLevel.BASIC, PiiLevel.SENSITIVE]
URL = "https://example.com/p?token=SYNTHTOKEN&phone=0812345678"
SHAPES: dict[str, Callable[[str], Any]] = {
    "list": lambda s: [s],
    "tuple": lambda s: (s,),
    "nested": lambda s: [[(s,)]],
    "dict": lambda s: [{"k": s}],
}
FIELDS = [
    ("headers", "X-Next"),
    ("headers", "Referer"),
    ("pairs", "X-Next"),
    ("pairs", "Referer"),
    ("env", "HTTP_X_NEXT"),
    ("env", "HTTP_REFERER"),
    ("env", "QUERY_STRING"),
    ("env", "REQUEST_URI"),
    ("env", "CUSTOM_TARGET"),
]


def _scrubbed(where: str, name: str, value: Any, level: PiiLevel, **extra: Any) -> str:
    if where == "pairs":
        request: Any = {"headers": [[name, value]]}
    else:
        request = {where: {name: value}}
    return json.dumps(scrub_event({"request": request}, level=level, **extra)["request"])


@pytest.mark.parametrize("level", LEVELS)
@pytest.mark.parametrize("shape", SHAPES)
@pytest.mark.parametrize("where,name", FIELDS)
def test_url_rules_apply_to_each_item(where: str, name: str, shape: str, level: PiiLevel) -> None:
    text = "token=SYNTHTOKEN&phone=0812345678" if name == "QUERY_STRING" else URL
    out = _scrubbed(where, name, SHAPES[shape](text), level)
    assert "SYNTHTOKEN" not in out
    assert "0812345678" not in out


@pytest.mark.parametrize("level", LEVELS)
@pytest.mark.parametrize("shape", SHAPES)
@pytest.mark.parametrize(
    "where,name",
    [
        ("headers", "Authorization"),
        ("pairs", "Authorization"),
        ("env", "HTTP_AUTHORIZATION"),
        ("env", "HTTP_COOKIE"),
        ("env", "CSRF_COOKIE"),
    ],
)
def test_name_rules_apply_to_containers(where: str, name: str, shape: str, level: PiiLevel) -> None:
    assert "SYNTH" not in _scrubbed(where, name, SHAPES[shape]("Bearer SYNTH"), level)


@pytest.mark.parametrize("level", LEVELS)
@pytest.mark.parametrize("where,name", [("headers", "X-Meta"), ("env", "HTTP_X_META")])
def test_inner_key_rules_apply(where: str, name: str, level: PiiLevel) -> None:
    assert "SYNTH" not in _scrubbed(where, name, [{"authorization": "SYNTH"}], level)


@pytest.mark.parametrize("option", ["extra_drop", "extra_mask", "extra_hash"])
@pytest.mark.parametrize(
    "name,rule",
    [
        ("HTTP_X_ITEM", "x-item"),
        ("CUSTOM_ITEM", "custom_item"),
        ("QUERY_STRING", "query_string"),
        ("PATH_INFO", "path_info"),
    ],
)
def test_operator_rules_apply_to_env_containers(name: str, rule: str, option: str) -> None:
    extra: Any = {option: frozenset({rule})}
    assert "SYNTHVALUE" not in _scrubbed("env", name, ["SYNTHVALUE"], PiiLevel.SENSITIVE, **extra)


@pytest.mark.parametrize("level", LEVELS)
@pytest.mark.parametrize("where,name", [("headers", "X-Count"), ("env", "HTTP_X_COUNT")])
def test_scalars_are_kept(where: str, name: str, level: PiiLevel) -> None:
    out = _scrubbed(where, name, [1, 2.5, True, None, ""], level)
    assert '[1, 2.5, true, null, ""]' in out


@pytest.mark.parametrize(
    "where,name", [("headers", "X-Next"), ("env", "HTTP_X_NEXT"), ("pairs", "X-Next")]
)
def test_deep_values_are_bounded(where: str, name: str) -> None:
    value: Any = URL
    for _ in range(600):
        value = [value]
    assert "[Filtered]" in _scrubbed(where, name, value, PiiLevel.BASIC)
