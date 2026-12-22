"""Differential tests: the fused visit-once walk equals the multi-pass reference (#100)."""

from __future__ import annotations

import copy
from typing import Any, Callable, Dict, FrozenSet, Optional

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from observe_kit.pii_rules import PiiLevel
from observe_kit.sentry import config

_KEYS = (
    st.sampled_from(
        [
            "phone",
            "email",
            "url",
            "message",
            "value",
            "params",
            "db.statement",
            "http.query",
            "Phone",
            "a@b.co",
            "b'phone'",
            "b'url'",
            "x",
            "token",
            "ip",
            "ip_address",
            "k",
        ]
    )
    | st.sampled_from([b"phone", b"x", b"url"])
    | st.integers(0, 2)
)
_LEAVES = (
    st.sampled_from(
        [
            "alice@example.com",
            "/s?phone=0812345678",
            "https://u:p@h/p?token=abc&x=1",
            "plain",
            "SELECT 1",
            "a%40b.com",
            "",
        ]
    )
    | st.sampled_from([b"alice@example.com", b"x"])
    | st.none()
    | st.integers()
    | st.booleans()
)


def _nodes() -> st.SearchStrategy[Any]:
    return st.recursive(
        _LEAVES,
        lambda c: st.one_of(
            st.dictionaries(_KEYS, c, max_size=4),
            st.lists(c, max_size=4),
            st.lists(st.tuples(_KEYS, c).map(list), min_size=1, max_size=3),
            st.lists(c, max_size=3).map(tuple),
            st.lists(st.sampled_from(["a@b.co", "x", 1]), max_size=3).map(frozenset),
        ),
        max_leaves=14,
    )


_SETS = st.none() | st.frozensets(
    st.sampled_from(["phone", "token", "k", "x", "url", "message", "ip", "email"]), max_size=3
)


@settings(max_examples=400, deadline=None, suppress_health_check=list(HealthCheck))
@given(
    node=st.one_of(st.dictionaries(_KEYS, _nodes(), max_size=5), st.lists(_nodes(), max_size=4)),
    level=st.sampled_from([PiiLevel.BASIC, PiiLevel.SENSITIVE]),
    drop=_SETS,
    mask=_SETS,
    hsh=_SETS,
)
def test_fused_walk_equals_multi_pass_reference(
    node: Any,
    level: PiiLevel,
    drop: Optional[FrozenSet[str]],
    mask: Optional[FrozenSet[str]],
    hsh: Optional[FrozenSet[str]],
) -> None:
    opts, _, content = config._build_opts(level, "salt", drop, mask, hsh)
    expected = config._fused_reference(copy.deepcopy(node), content, opts)
    assert config._fused_walk(copy.deepcopy(node), content, opts) == expected


def test_fused_walk_does_not_mutate_aliased_children_twice() -> None:
    shared = {"phone": "0812345678", "ip": "192.0.2.1"}
    opts, _, content = config._build_opts(PiiLevel.SENSITIVE, "salt", None, None, None)
    out = config._fused_walk({"a": shared, "b": shared}, content, opts)
    assert out["a"] == out["b"]


_PLACES: Dict[str, Callable[[Any, Dict[Any, Any]], Dict[Any, Any]]] = {
    "extra": lambda data, mark: {**mark, "extra": data},
    "contexts": lambda data, mark: {**mark, "contexts": {"c": data}},
    "user": lambda data, mark: {**mark, "user": data},
    "breadcrumbs": lambda data, mark: {"breadcrumbs": {"values": [{**mark, "data": data}]}},
    "spans": lambda data, mark: {"spans": [{**mark, "data": data}]},
    "frames": lambda data, mark: {
        "exception": {"values": [{"stacktrace": {"frames": [{**mark, "vars": data}]}}]}
    },
}


def _without_marker(node: Any) -> Any:
    if isinstance(node, dict):
        return {k: _without_marker(v) for k, v in node.items() if k != "marker"}
    return [_without_marker(v) for v in node] if isinstance(node, list) else node


@pytest.mark.parametrize("pairs", [list, tuple])
@pytest.mark.parametrize("place", sorted(_PLACES))
def test_pair_list_is_handled_the_same_on_both_paths(
    place: str, pairs: Callable[[Any], Any]
) -> None:
    def run(mark: Dict[Any, Any]) -> Any:
        data = {"a": {"Tags": pairs([["phone", "0812345678"], ["k", "v"]])}}
        event = _PLACES[place](data, mark)
        return _without_marker(config.scrub_event(event, level=PiiLevel.BASIC))

    other = run({b"marker": 1})
    assert other == run({})
    assert "0812345678" not in repr(other)


@pytest.mark.parametrize(
    "names",
    [
        pytest.param(["password"], id="variant-a"),
        pytest.param([b"password"], id="variant-b"),
        pytest.param([bytearray(b"password")], id="variant-c"),
        pytest.param([b"password", "password"], id="variant-d"),
    ],
)
@pytest.mark.parametrize("nested", [False, True], ids=["shape-a", "shape-b"])
@pytest.mark.parametrize("place", sorted(_PLACES))
def test_credential_pairs_are_redacted_on_both_paths(place: str, nested: bool, names: Any) -> None:
    def run(mark: Dict[Any, Any]) -> Any:
        pairs: Any = [[name, "s3cret"] for name in names] + [["k", "v"]]
        data = {"a": {"Tags": [["w", pairs]] if nested else pairs}}
        event = _PLACES[place](data, mark)
        return _without_marker(config.scrub_event(event, level=PiiLevel.BASIC))

    other = run({b"marker": 1})
    assert other == run({})
    assert "s3cret" not in repr(other)
