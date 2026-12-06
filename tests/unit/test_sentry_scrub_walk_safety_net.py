"""Safety net for the single-walk scrubber refactor (#100).

Pins behaviour of ``config.scrub_event`` that the separate traversal passes own, so the
refactor to one walk cannot silently change it.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
from pathlib import Path
from typing import Any, Dict, FrozenSet, List, Optional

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
