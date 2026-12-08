"""Regression tests for ``config.scrub_event``.

Pins the output for a range of event shapes, and how often each container is visited, so a
change to the traversal passes cannot silently alter either.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
from collections import Counter
from pathlib import Path
from typing import Any, Dict, FrozenSet, Iterator, List, Optional, Set, Tuple

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from observe_kit.pii_rules import PiiLevel
from observe_kit.sentry import config

SENSITIVE = PiiLevel.SENSITIVE
BASIC = PiiLevel.BASIC
_CELLS = Path(__file__).parent / "data" / "sentry_scrub_golden_cells.json"
_ONCE = frozenset({"tenant_note"})


def _hash(v: str) -> str:
    return config._hash_value(v, "salt")


def scrub(
    event: Dict[str, Any],
    level: PiiLevel,
    extra_hash: Optional[frozenset[str]] = None,
    extra_mask: Optional[frozenset[str]] = None,
) -> Dict[str, Any]:
    return config.scrub_event(event, None, level, "salt", None, extra_mask, extra_hash)


def test_custom_key_in_contexts_hashed_once() -> None:
    out = scrub({"contexts": {"c": {"tenant_note": "acme"}}}, SENSITIVE, extra_hash=_ONCE)
    assert out["contexts"]["c"]["tenant_note"] == _hash("acme")


def test_custom_key_in_span_and_breadcrumb_data_hashed_once() -> None:
    event = {
        "spans": [{"data": {"tenant_note": "acme"}}],
        "breadcrumbs": {"values": [{"data": {"tenant_note": "acme"}}]},
    }
    out = scrub(event, SENSITIVE, extra_hash=_ONCE)
    assert out["spans"][0]["data"]["tenant_note"] == _hash("acme")
    assert out["breadcrumbs"]["values"][0]["data"]["tenant_note"] == _hash("acme")


def test_custom_key_in_request_data_hashed_once() -> None:
    out = scrub({"request": {"data": {"tenant_note": "acme"}}}, SENSITIVE, extra_hash=_ONCE)
    assert out["request"]["data"]["tenant_note"] == _hash("acme")


def _jsonable(obj: Any) -> Any:
    return json.loads(json.dumps(obj, default=lambda o: sorted(map(str, o)), sort_keys=True))


def _load() -> Dict[str, Any]:
    return json.loads(_CELLS.read_text()) if _CELLS.exists() else {}


def _store(data: Dict[str, Any]) -> None:
    _CELLS.write_text(json.dumps(data, indent=1, sort_keys=True) + "\n")


def _cell(name: str, out: Any) -> None:
    """Compare ``out`` with the recorded cell ``name`` (``UPDATE_GOLDEN=1`` records it)."""
    out = _jsonable(out)
    golden = _load()
    if os.environ.get("UPDATE_GOLDEN"):
        golden[name] = out
        _store(golden)
    assert out == golden[name]


_VARIANTS = {
    "basic": (BASIC, None, None),
    "sensitive": (SENSITIVE, None, None),
    "sensitive-ops": (SENSITIVE, frozenset({"k"}), frozenset({"note"})),
}


@pytest.mark.parametrize("variant", sorted(_VARIANTS))
def test_golden_event_with_set_and_frozenset_leaves(variant: str) -> None:
    level, hsh, mask = _VARIANTS[variant]
    event = {
        "extra": {
            "s": {"a@b.co", "x"},
            "f": frozenset({"c@d.co", "x"}),
            "k": "v",
            "note": "n",
            "lst": [("a@b.co", b"c@d.co"), {"e@f.co"}, frozenset({"phone"})],
        },
        "logentry": {"message": "%s", "params": (b"alice@example.com", "plain")},
        "request": {"data": {"items": ({"phone": "0812345678"}, {"e": "a@b.co"}), "k": "v"}},
        "tags": (("phone", "0812345678"), ("who", "alice@example.com")),
    }
    out = scrub(event, level, hsh, mask)
    # Sets come out as lists in set-iteration order (PYTHONHASHSEED-dependent): sort them.
    for key in ("s", "f"):
        assert isinstance(out["extra"][key], list)
        out["extra"][key] = sorted(out["extra"][key])
    _cell(f"sets:{variant}", out)


@pytest.mark.parametrize("variant", sorted(_VARIANTS))
def test_golden_event_with_unclean_keys_not_held(variant: str) -> None:
    """Parents with keys ``_clean_keys`` rejects are not held, so the multi-pass path runs."""
    level, hsh, mask = _VARIANTS[variant]
    body = {"phone": "0812345678", "e": "alice@example.com", "k": "v", "note": "n"}
    bad: Dict[Any, Any] = {b"x": 1, "b'phone'": "0812345678"}
    event: Dict[str, Any] = {
        **bad,
        "extra": dict(body),
        "contexts": {"c": dict(body)},
        "user": {"email": "alice@example.com"},
        "spans": [{**bad, "data": dict(body)}],
        "breadcrumbs": {"values": [{**bad, "data": dict(body)}]},
        "exception": {"values": [{"stacktrace": {"frames": [{**bad, "vars": dict(body)}]}}]},
    }
    probe: Dict[str, Any] = copy.deepcopy(
        event
    )  # scrub_event mutates in place, so copy before scrubbing
    _cell(f"unclean:{variant}", scrub(event, level, hsh, mask))

    # The bad-key parents are not held (multi-pass path); a clean sibling parent still is.
    clean_span = {"data": dict(body)}
    clean_crumb = {"data": dict(body)}
    clean_frame = {"vars": dict(body)}
    probe["spans"].append(clean_span)
    probe["breadcrumbs"]["values"].append(clean_crumb)
    probe["exception"]["values"][0]["stacktrace"]["frames"].append(clean_frame)
    _, _, content = config._build_opts(level, "salt", None, mask, hsh)
    config._hold_fusable(probe, content)
    for unheld in (
        probe["extra"],
        probe["contexts"],
        probe["user"],
        probe["spans"][0]["data"],
        probe["breadcrumbs"]["values"][0]["data"],
        probe["exception"]["values"][0]["stacktrace"]["frames"][0]["vars"],
    ):
        assert unheld is not config._HELD
    for held in (clean_span["data"], clean_crumb["data"], clean_frame["vars"]):
        assert held is config._HELD


def _canon(o: Any) -> str:
    """Order-stable ``repr`` (sets sorted, dict order kept) that keeps int/bytes keys apart."""
    if isinstance(o, dict):
        return "{" + ", ".join(f"{k!r}: {_canon(v)}" for k, v in o.items()) + "}"
    if isinstance(o, (list, tuple)):
        return type(o).__name__ + "[" + ", ".join(_canon(v) for v in o) + "]"
    if isinstance(o, (set, frozenset)):
        return type(o).__name__ + "{" + ", ".join(sorted(map(repr, o))) + "}"
    return repr(o)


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
            # int members only: a scrubbed set becomes a list in set-iteration order, which
            # varies with PYTHONHASHSEED for str members and would make the recorded hashes flaky.
            st.lists(st.sampled_from([1, 2, 3]), max_size=3).map(frozenset),
        ),
        max_leaves=14,
    )


_SETS = st.none() | st.frozensets(
    st.sampled_from(["phone", "token", "k", "x", "url", "message", "ip", "email"]), max_size=3
)


def test_fused_walk_matches_recorded_corpus() -> None:
    """Frozen oracle: ``_fused_walk`` output per Hypothesis example equals the recorded hash.

    The hashes were recorded from ``_fused_walk`` while it was proven equal to the multi-pass
    ``_fused_reference`` (``test_fused_walk_equals_multi_pass_reference`` passed on the commit
    that recorded them, 2026-12-06, branch ``test/100-s0-safety-net``), so the single-walk
    refactor can drop the reference and still be held to it. The strategies mirror that test
    except the frozenset one, which is int-only: string set order varies with PYTHONHASHSEED.

    The example sequence depends on the pinned Hypothesis version, ``derandomize=True`` and
    the SOURCE of ``run()`` (Hypothesis seeds from it), hence ``run()`` only collects examples
    and must not be edited. If an upgrade changes the sequence, regenerate on a commit that
    still has ``_fused_reference`` and its differential test. This rewrites ALL cells in the
    cells file, not only the corpus::

        UPDATE_GOLDEN=1 uv run pytest tests/unit/test_sentry_scrub_walk_safety_net.py -q --no-cov
        uv run pytest tests/unit/test_sentry_scrub_fused_walk.py \\
            tests/unit/test_sentry_scrub_walk_safety_net.py -q --no-cov

    Then ``git diff --stat tests/unit/data/sentry_scrub_golden_cells.json`` must show only the
    ``corpus`` list changed. The recorded hashes also depend on the Django settings the repo's
    root conftest sets up, so they differ when run outside pytest.
    """
    examples: List[Any] = []

    @settings(
        max_examples=400, derandomize=True, deadline=None, suppress_health_check=list(HealthCheck)
    )
    @given(
        node=st.one_of(
            st.dictionaries(_KEYS, _nodes(), max_size=5), st.lists(_nodes(), max_size=4)
        ),
        level=st.sampled_from([BASIC, SENSITIVE]),
        drop=_SETS,
        mask=_SETS,
        hsh=_SETS,
    )
    # Do not edit run(): changing its source changes the Hypothesis seed (invalidates the corpus).
    def run(
        node: Any,
        level: PiiLevel,
        drop: Optional[FrozenSet[str]],
        mask: Optional[FrozenSet[str]],
        hsh: Optional[FrozenSet[str]],
    ) -> None:
        examples.append((node, level, drop, mask, hsh))

    run()
    seen: List[str] = []
    for node, level, drop, mask, hsh in examples:
        opts, _, content = config._build_opts(level, "salt", drop, mask, hsh)
        out = config._fused_walk(copy.deepcopy(node), content, opts)
        seen.append(hashlib.sha256(_canon(out).encode()).hexdigest())
    if os.environ.get("UPDATE_GOLDEN"):
        golden = _load()
        golden["corpus"] = seen
        _store(golden)
    assert seen == _load()["corpus"], (
        "regenerate on a commit that still has _fused_reference (see docstring)"
    )


@pytest.mark.parametrize("pairs", [False, True], ids=["dict-headers", "pair-headers"])
@pytest.mark.parametrize("masked", [False, True], ids=["no-mask", "mask-remote_addr"])
@pytest.mark.parametrize("level", [BASIC, SENSITIVE], ids=["basic", "sensitive"])
def test_hash_ip_fields_after_fold_unchanged(level: PiiLevel, masked: bool, pairs: bool) -> None:
    ip = "192.0.2.1"
    headers: Any = [[b"X-Real-IP", ip.encode()]] if pairs else {b"X-Real-IP": ip.encode()}
    event = {
        "request": {"env": {"REMOTE_ADDR": ip}, "headers": headers},
        "user": {"ip_address": ip},
    }
    out = scrub(event, level, extra_mask=frozenset({"remote_addr"}) if masked else None)
    got = (
        out["request"]["env"]["REMOTE_ADDR"],
        out["request"]["headers"],
        out["user"]["ip_address"],
    )
    h = _hash(ip) if level is SENSITIVE else ip
    # mask names are lower-cased DB names ("REMOTE_ADDR" would not match); a mask wins on env only
    env = "19***" if masked else h
    hdr: Any = [["X-Real-IP", h]] if pairs else {"X-Real-IP": h}
    assert got == (env, hdr, h)


# --- visit ledger ---------------------------------------------------------------
_PASSES = (
    "_redact_app_secrets",
    "_hold_fusable",
    "_normalize_bytes_leaves",
    "_scrub_request",
    "_scrub_metadata",
    "_scrub_trace_metadata",
    "_scrub_sections",
    "_walk_with_saved_fields",
    "_release_held",
    "_hash_ip_fields",
    "trim_masked_names_in_place",
)
_ITERS: Counter[str] = Counter()
_SEEN: Set[Tuple[str, str]] = set()
_NOW = [""]


def _mark(tag: str) -> None:
    if _NOW[0]:
        _ITERS[tag] += 1
        _SEEN.add((tag, _NOW[0]))


class _CountingDict(Dict[Any, Any]):
    tag = ""

    def __iter__(self) -> Any:
        _mark(self.tag)
        return dict.__iter__(self)

    def items(self) -> Any:
        _mark(self.tag)
        return dict.items(self)

    def keys(self) -> Any:
        _mark(self.tag)
        return dict.keys(self)

    def values(self) -> Any:
        _mark(self.tag)
        return dict.values(self)


class _CountingList(List[Any]):
    tag = ""

    def __iter__(self) -> Any:
        _mark(self.tag)
        return list.__iter__(self)


def _count(node: Any, path: str) -> Any:
    """Make ``node`` and every dict/list below it counting, without counting that."""
    if isinstance(node, dict):
        if not isinstance(node, _CountingDict):
            node = _CountingDict(node)
            node.tag = path or "<event>"
        for key, value in list(dict.items(node)):
            if isinstance(value, (dict, list)):
                child = f"{path}.{key}" if path else str(key)
                dict.__setitem__(node, key, _count(value, child))
    else:
        if not isinstance(node, _CountingList):
            node = _CountingList(node)
            node.tag = path
        for i, value in enumerate(list.__iter__(node)):
            if isinstance(value, (dict, list)):
                list.__setitem__(node, i, _count(value, f"{path}[]"))
    return node


def _visits(
    monkeypatch: pytest.MonkeyPatch, event: Dict[str, Any], level: PiiLevel
) -> Dict[str, Tuple[int, int]]:
    """``{container path: (passes that iterate it, iterations)}`` for one ``scrub_event``.

    Copies made by a pass are re-instrumented after it, so later passes still count.
    """
    plain = scrub(copy.deepcopy(event), level)
    root = _count(copy.deepcopy(event), "")
    _ITERS.clear()
    _SEEN.clear()
    for name in _PASSES:
        real = getattr(config, name, None)
        if real is None:
            continue

        def spy(*args: Any, _real: Any = real, _name: str = name) -> Any:
            if _NOW[0]:  # a recursive call inside a pass
                return _real(*args)
            _NOW[0] = _name
            try:
                return _real(*args)
            finally:
                _NOW[0] = ""
                _count(root, "")

        monkeypatch.setattr(config, name, spy)
    assert config.scrub_event(root, None, level, "salt") == plain
    passes = Counter(tag for tag, _ in _SEEN)
    return {tag: (passes[tag], _ITERS[tag]) for tag in sorted(passes)}


def _ledger_event() -> Dict[str, Any]:
    def d() -> Dict[str, Any]:
        return {"a": "x"}

    return {
        "message": "m",
        "logentry": {"message": "%s", "params": ["p"]},
        "tags": {"t": "x"},
        "extra": d(),
        "contexts": {"c": d()},
        "user": {"id": "1"},
        "request": {
            "headers": {"X-A": "1"},
            "env": {"REMOTE_ADDR": "192.0.2.1"},
            "data": d(),
            "query_string": [["q", "1"]],
        },
        "breadcrumbs": {"values": [{"message": "m", "data": d()}]},
        "exception": {"values": [{"value": "v", "stacktrace": {"frames": [{"vars": d()}]}}]},
        "spans": [{"description": "d", "tags": {"t": "x"}, "data": d()}],
    }


@pytest.mark.parametrize("level", [BASIC, SENSITIVE], ids=["basic", "sensitive"])
def test_container_visit_ledger(monkeypatch: pytest.MonkeyPatch, level: PiiLevel) -> None:
    got = _visits(monkeypatch, _ledger_event(), level)
    _cell(f"ledger:{level.name}", got)


# --- final output step ---------------------------------------------------------------
_ESC = "/u/john.jos" + chr(92) + "xe9@example.com"


def _surfaces() -> Dict[str, Any]:
    t = _ESC
    return {
        "message": t,
        "server_name": t,
        "transaction": t,
        "logentry": {"message": t, "params": [t]},
        "tags": {"t": t},
        "extra": {"e": t},
        "contexts": {"c": {"e": t}},
        "user": {"n": t},
        "request": {
            "url": "https://h" + t,
            "headers": {"X-A": t},
            "env": {"X": t},
            "data": json.dumps({"e": t}),
            "query_string": {"q": t},
        },
        "breadcrumbs": {"values": [{"message": t, "data": {"e": t}}]},
        "exception": {"values": [{"value": t, "stacktrace": {"frames": [{"vars": {"e": t}}]}}]},
        "spans": [{"description": t, "tags": {"t": t}, "data": {"e": t}}],
    }


def _strings(node: Any, path: str = "") -> Iterator[Tuple[str, str]]:
    if isinstance(node, dict):
        for key, value in node.items():
            yield from _strings(value, f"{path}.{key}")
    elif isinstance(node, list):
        for i, value in enumerate(node):
            yield from _strings(value, f"{path}[{i}]")
    elif isinstance(node, str):
        yield path, node


@pytest.mark.parametrize("level", [BASIC, SENSITIVE], ids=["basic", "sensitive"])
def test_output_step_covers_every_surface_and_only_removes(
    monkeypatch: pytest.MonkeyPatch, level: PiiLevel
) -> None:
    out = scrub(_surfaces(), level)
    _cell(f"output-step:{level.name}", out)
    monkeypatch.setattr(config, "trim_masked_names_in_place", lambda obj: None)
    before = dict(_strings(scrub(_surfaces(), level)))
    after = dict(_strings(out))
    assert after.keys() == before.keys()
    for path, text in after.items():
        rest = iter(before[path])
        assert all(char in rest for char in text), path  # a subsequence: removal only
    assert sum(after[p] != before[p] for p in after) >= 15


def test_output_step_runs_last(monkeypatch: pytest.MonkeyPatch) -> None:
    order: List[str] = []
    for name in ("_release_held", "_hash_ip_fields", "trim_masked_names_in_place"):
        real = getattr(config, name)

        def spy(*args: Any, _real: Any = real, _name: str = name) -> Any:
            order.append(_name)
            return _real(*args)

        monkeypatch.setattr(config, name, spy)
    scrub(_ledger_event(), SENSITIVE)
    assert order == ["_release_held", "_hash_ip_fields", "trim_masked_names_in_place"]


# --- bytes keys on containers (S1) ---------------------------------------------------
@pytest.mark.parametrize("variant", sorted(_VARIANTS))
def test_bytes_keys_on_containers_golden(variant: str) -> None:
    level, hsh, mask = _VARIANTS[variant]
    body = {"phone": "0812345678"}
    event: Dict[Any, Any] = {
        b"request": {b"headers": {b"X-Note": "alice@example.com"}, b"data": dict(body)},
        b"tags": dict(body),
        b"breadcrumbs": {b"values": [{b"data": dict(body), b"message": "alice@example.com"}]},
        b"spans": [{b"data": dict(body), b"description": "alice@example.com"}],
        b"exception": {b"values": [{b"stacktrace": {b"frames": [{b"vars": dict(body)}]}}]},
    }
    _cell(f"bytes-containers:{variant}", scrub(event, level, hsh, mask))


# --- shapes only the whole-event walk reaches (S4) -----------------------------------
@pytest.mark.parametrize("variant", sorted(_VARIANTS))
def test_unowned_keys_and_shapes_golden(variant: str) -> None:
    level, hsh, mask = _VARIANTS[variant]
    m = "alice@example.com"
    shapes: List[Dict[str, Any]] = [
        {
            m: 1,
            "foo": {"n": [m]},
            "request": {m: "v", "other": [m], "inferred": {"n": m}},
            "spans": [m, {m: 1, "other": {"n": m}}],
            "breadcrumbs": {"values": [m, {m: 1}], "other": m},
            "threads": {"values": [m, {m: 1, "stacktrace": m}]},
            "exception": m,
            "logentry": m,
            "tags": m,
            "extra": m,
            "contexts": [m],
            "user": [m],
        },
        {"request": m, "spans": m, "breadcrumbs": m, "threads": m},
    ]
    _cell(f"unowned:{variant}", [scrub(e, level, hsh, mask) for e in shapes])


# --- hash once on every section (S4) -------------------------------------------------
_HASH_SURFACES: Dict[str, Tuple[Dict[str, Any], Tuple[Any, ...]]] = {
    "tags": ({"tags": {"tenant_note": "acme"}}, ("tags",)),
    "params": ({"logentry": {"params": {"tenant_note": "acme"}}}, ("logentry", "params")),
    "env": ({"request": {"env": {"tenant_note": "acme"}}}, ("request", "env")),
    "root": ({"tenant_note": "acme"}, ()),
    "crumb-unclean": (
        {"breadcrumbs": {"values": [{b"x": 1, "data": {"tenant_note": "acme"}}]}},
        ("breadcrumbs", "values", 0, "data"),
    ),
    "span-unclean": ({"spans": [{b"x": 1, "data": {"tenant_note": "acme"}}]}, ("spans", 0, "data")),
}


@pytest.mark.parametrize("surface", sorted(_HASH_SURFACES))
def test_custom_hash_key_once_on_every_section(surface: str) -> None:
    event, path = _HASH_SURFACES[surface]
    out: Any = scrub(copy.deepcopy(event), SENSITIVE, extra_hash=_ONCE)
    for step in path:
        out = out[step]
    assert out["tenant_note"] == _hash("acme")


# --- bytes decoded once (S1) ---------------------------------------------------------
_E = b"alice@example.com"
_BYTES_SURFACES: Dict[str, Dict[str, Any]] = {
    "headers-value": {"request": {"headers": {"X-Note": _E}}},
    "headers-key": {"request": {"headers": {b"X-Note": "alice@example.com"}}},
    "env": {"request": {"env": {"X": _E}}},
    "data": {"request": {"data": {"a": _E}}},
    "tags": {"tags": {"t": _E}},
    "extra": {"extra": {"e": _E}},
    "contexts": {"contexts": {"c": {"e": _E}}},
    "params": {"logentry": {"params": [_E]}},
    "message": {"message": _E},
    "crumb-message": {"breadcrumbs": {"values": [{"message": _E}]}},
    "span-description": {"spans": [{"description": _E}]},
    "exception-value": {"exception": {"values": [{"value": _E}]}},
}


@pytest.mark.parametrize("level", [BASIC, SENSITIVE], ids=["basic", "sensitive"])
@pytest.mark.parametrize("surface", sorted(_BYTES_SURFACES))
def test_bytes_leaf_decoded_exactly_once_per_surface(
    monkeypatch: pytest.MonkeyPatch, surface: str, level: PiiLevel
) -> None:
    calls: List[Any] = []
    real = config._decode_bytes_leaf
    monkeypatch.setattr(config, "_decode_bytes_leaf", lambda v: (calls.append(v), real(v))[1])
    out = scrub(copy.deepcopy(_BYTES_SURFACES[surface]), level)
    assert len(calls) == 1
    assert "alice@" not in repr(out)
    _cell(f"bytes:{surface}:{level.name}", out)


def _nest(depth: int) -> Dict[str, Any]:
    node: Dict[str, Any] = {"e": "alice@example.com"}
    for _ in range(depth):
        node = {"k": node}
    return node


@pytest.mark.parametrize("surface", ["data", "extra", "contexts", "crumb", "tags"])
def test_depth_200_event_scrubs_on_every_surface(surface: str) -> None:
    node = _nest(200)
    event = {
        "data": {"request": {"data": node}},
        "extra": {"extra": node},
        "contexts": {"contexts": {"c": node}},
        "crumb": {"breadcrumbs": {"values": [{"data": node}]}},
        "tags": {"tags": {"t": node}},
    }[surface]
    assert "alice@" not in repr(scrub(event, SENSITIVE))


# --- shapes _fused_reference owns today (S2) -----------------------------------------
_REF_SHAPES: Dict[str, Dict[str, Any]] = {
    "tuple": {"extra": ("alice@example.com", b"alice@example.com", {"phone": "1"}, ("a@b.co",))},
    "frozenset": {"extra": frozenset({1, 2})},
    "tuple-pairs": {"data": [("phone", "0812345678"), ("e", b"a@b.co")]},
    "bytes-key-pairs": {"data": [[b"phone", "0812345678"]]},
    "nested-in-list": {"l": [("a@b.co",), frozenset({1})]},
}


@pytest.mark.parametrize("level", [BASIC, SENSITIVE], ids=["basic", "sensitive"])
@pytest.mark.parametrize("case", sorted(_REF_SHAPES))
def test_fused_walk_reference_shapes_golden(case: str, level: PiiLevel) -> None:
    opts, _, content = config._build_opts(level, "salt", None, None, None)
    out = config._fused_walk(copy.deepcopy(_REF_SHAPES[case]), content, opts)
    _cell(f"shapes:{case}:{level.name}", out)


def test_fused_walk_aliased_children_in_tuple_and_pair_parents() -> None:
    shared = {"phone": "0812345678", "ip": "192.0.2.1"}
    node = {"a": (shared, shared), "b": [shared], "data": [("x", shared)]}
    opts, _, content = config._build_opts(SENSITIVE, "salt", None, None, frozenset({"ip"}))
    out = config._fused_walk(node, content, opts)
    copies = [out["a"][0], out["a"][1], out["b"][0], out["data"][0][1]]
    assert all(c == copies[0] for c in copies)
    assert copies[0]["ip"] == _hash("192.0.2.1")
    assert shared == {"phone": "0812345678", "ip": "192.0.2.1"}


def test_masked_key_collision_order_in_tuple_and_pair_parents() -> None:
    keys = {"alice@example.com": 1, "amy@example.com": 2}
    opts, _, content = config._build_opts(BASIC, "salt", None, None, None)
    out = config._fused_walk({"t": (dict(keys),), "data": [("k", dict(keys))]}, content, opts)
    for got in (out["t"][0], out["data"][0][1]):
        assert list(got) == ["a***@example.com", "a***@example.com#2"]


# --- request and metadata sections (S3) ----------------------------------------------
_REQUEST_SHAPES: Dict[str, Dict[str, Any]] = {
    "headers-dict": {"headers": {"Authorization": "x", "Referer": "https://h/p?e=a@b.co"}},
    "headers-pairs": {"headers": [["Authorization", "x"], ["X-Next", "/s?phone=0812345678"]]},
    "headers-tuples": {"headers": (("Authorization", "x"), ("X-Real-IP", "192.0.2.1"))},
    "cookies-dict": {"cookies": {"s": "x"}},
    "cookies-str": {"cookies": "s=x"},
    "env": {
        "env": {
            "QUERY_STRING": "phone=0812345678",
            "HTTP_REFERER": "https://h/p?e=a@b.co",
            "REMOTE_ADDR": "192.0.2.1",
        }
    },
    "query-str": {"query_string": "phone=0812345678&k=v&note=n"},
    "query-pairs": {"query_string": [["phone", "0812345678"], ["token", ["a@b.co", "s"]]]},
    "data-dict": {"data": {"phone": "0812345678", "next": "/s?e=a@b.co"}},
    "data-json": {"data": '{"phone": "0812345678", "k": "v"}'},
    "data-form": {"data": "phone=0812345678&k=v"},
    "url": {"url": "https://h/p?phone=0812345678#access_token=x", "fragment": "e=a@b.co"},
}


@pytest.mark.parametrize("variant", sorted(_VARIANTS))
@pytest.mark.parametrize("shape", sorted(_REQUEST_SHAPES))
def test_request_section_golden(shape: str, variant: str) -> None:
    level, hsh, mask = _VARIANTS[variant]
    event = {"request": copy.deepcopy(_REQUEST_SHAPES[shape])}
    _cell(f"section:{shape}:{variant}", scrub(event, level, hsh, mask))


@pytest.mark.parametrize("variant", sorted(_VARIANTS))
def test_metadata_section_golden(variant: str) -> None:
    level, hsh, mask = _VARIANTS[variant]
    event = {
        "server_name": "a@b.co",
        "release": "1.0",
        "tags": [["phone", "0812345678"], ["k", "v"]],
        "logentry": {"message": "%s", "params": ["a@b.co", {"phone": "1"}]},
        "transaction": "/s?phone=0812345678",
        "breadcrumbs": {"values": [{"category": "note", "message": "a@b.co"}]},
        "spans": [{"op": "db", "description": "SELECT 1", "tags": {"phone": "1"}}],
    }
    _cell(f"section:metadata:{variant}", scrub(event, level, hsh, mask))


# --- section keys and value types ----------------------------------------------------
_URL = "https://h/p?phone=0812345678"
_SECTION_SHAPES: Dict[str, Dict[str, Any]] = {
    "dict-description": {"spans": [{"description": {"url": _URL}}]},
    "dict-transaction": {"transaction": {"url": _URL}},
    "list-breadcrumbs": {"breadcrumbs": [{"phone": "0812345678", "category": "c"}]},
    "other-case-names": {
        "Request": {"data": _URL},
        "Transaction": {"url": _URL},
        "request": {"Headers": {"url": _URL}, "Data": _URL},
        "spans": [{"Description": {"url": _URL}}],
    },
}


@pytest.mark.parametrize("variant", sorted(_VARIANTS))
@pytest.mark.parametrize("shape", sorted(_SECTION_SHAPES))
def test_section_keys_and_value_types_golden(shape: str, variant: str) -> None:
    level, hsh, mask = _VARIANTS[variant]
    out = scrub(copy.deepcopy(_SECTION_SHAPES[shape]), level, hsh, mask)
    _cell(f"section-keys:{shape}:{variant}", out)


# --- bytes values and keys -----------------------------------------------------------
_BYTES_SHAPES: Dict[str, Dict[str, Any]] = {
    "scalars": {
        "transaction": b"/s?phone=0812345678",
        "server_name": _E,
        "request": {"cookies": b"s=x", "fragment": b"e=a@b.co", "url": b"https://h/p?e=a@b.co"},
        "spans": [{"op": b"db", "description": b"SELECT 1"}],
    },
    "user-ip": {"user": {b"ip_address": b"192.0.2.1"}},
    "nested-repr-keys": {
        "request": {
            "headers": {"X-A": {"b'phone'": "0812345678"}},
            "env": {"X": [{"b'phone'": "0812345678"}]},
        },
        "tags": {"t": {"b'phone'": "0812345678"}},
    },
    "unowned": {"foo": {b"url": b"/s?phone=0812345678", "l": [_E, (_E,), {b"phone": b"1"}]}},
    "whole-value-rules": {
        "request": {"data": {b"k": _E}, "query_string": [[b"k", _E]]},
        "tags": {"t": {b"k": _E}},
        "foo": {"url": [bytearray(b"x")]},
    },
    "no-clobber": {"request": {"headers": {"b'X-A'": "1", "X-A": "2"}}, "b'tags'": 1, "tags": {}},
}


@pytest.mark.parametrize("level", [BASIC, SENSITIVE], ids=["basic", "sensitive"])
@pytest.mark.parametrize("case", sorted(_BYTES_SHAPES))
def test_bytes_shapes_golden(case: str, level: PiiLevel) -> None:
    rules = frozenset({"data", "query_string", "url", "t"})
    out = scrub(copy.deepcopy(_BYTES_SHAPES[case]), level, extra_hash=rules)
    _cell(f"bytes-shapes:{case}:{level.name}", out)
