"""Behavioural pin for the decode-cap exhaustion branch in ``_scrub_url_if_carries`` (#95)."""

from __future__ import annotations

import json
import random
from typing import Any, Callable, Dict, Iterator, List
from urllib.parse import quote, unquote

import pytest

from observe_kit.pii_rules import PiiLevel
from observe_kit.sentry import config
from observe_kit.sentry.scrub.decode import MAX_DECODE_PASSES
from observe_kit.sentry.scrub.emails import _mask_emails

_OPTS = config._PiiOpts(level=PiiLevel.BASIC)
_URL = "https://h.example/p?phone=0812345678"


def _enc(value: str, layers: int) -> str:
    for _ in range(layers):
        value = quote(value, safe="")
    return value


@pytest.mark.parametrize("payload", [_URL, "phone=0812345678", "plain text", "alice@example.com"])
@pytest.mark.parametrize("layers", [MAX_DECODE_PASSES + 1, MAX_DECODE_PASSES + 2])
def test_scrub_url_if_carries_redacts_once_decode_cap_is_spent(payload: str, layers: int) -> None:
    assert config._scrub_url_if_carries(_enc(payload, layers), _OPTS) == "[Filtered]"


def test_scrub_url_if_carries_at_exactly_the_cap_is_not_exhausted() -> None:
    scrubbed = config._scrub_url_if_carries(_enc(_URL, MAX_DECODE_PASSES), _OPTS)
    assert scrubbed == "https://h.example/p?phone=08%2A%2A%2A"
    assert config._scrub_url_if_carries(_enc("plain text", MAX_DECODE_PASSES), _OPTS) is None


# --- Keep mode: ``_mask_emails(value, redact_on_exhaust=False)``, the URL-path masking ---

_DEEP = "alice@example.com"
_BASE = "https://app.example.com"
_SECOND = {"literal": "bob@example.com", "shallow": "carol%40example.com"}
_SURFACES: Dict[str, Callable[[str], Dict[str, Any]]] = {
    "request_url": lambda u: {"request": {"url": u}},
    "breadcrumb_url": lambda u: {
        "breadcrumbs": {"values": [{"category": "http", "data": {"url": u}}]}
    },
    "request_data_url": lambda u: {"request": {"url": _BASE + "/", "data": {"next": u}}},
}


def _deep_at(layers: int) -> str:
    """``alice@example.com`` with only its ``@`` percent-encoded ``layers`` times."""
    return "alice" + _enc("@", layers) + "example.com"


def _mixed(layers: int) -> str:
    return "bob@example.com/" + _deep_at(layers)


def _readable(out: Any, needle: str = _DEEP) -> bool:
    """True when ``needle`` is in ``out`` after decoding the JSON form up to 8 layers."""
    blob = json.dumps(out)
    for _ in range(8):
        if needle in blob:
            return True
        blob = unquote(blob)
    return needle in blob


@pytest.mark.parametrize("layers", [1, 2, 3])
def test_keep_mode_matches_default_up_to_three_layers(layers: int) -> None:
    value = _mixed(layers)
    assert _mask_emails(value, redact_on_exhaust=False) == _mask_emails(value)
    assert _mask_emails(value) == "b***@example.com/a***@example.com"


@pytest.mark.parametrize("layers", [4, 5, 6])
def test_default_mode_redacts_mixed_value_from_four_layers(layers: int) -> None:
    assert _mask_emails(_mixed(layers)) == "[Filtered]"


@pytest.mark.parametrize("layers", range(1, 9))
def test_keep_mode_never_leaves_a_deep_encoded_email_readable(layers: int) -> None:
    assert not _readable(_mask_emails(_mixed(layers), redact_on_exhaust=False))


def test_scrub_url_keeps_unrelated_escapes_in_path() -> None:
    out = config._scrub_url("https://h.example/users/alice%40example.com/files/a%2Fb", _OPTS)
    assert out == "https://h.example/users/a***@example.com/files/a%2Fb"


def test_mask_emails_keeps_unrelated_percent_beside_a_plain_email() -> None:
    assert _mask_emails("alice@example.com,progress=100%25") == "a***@example.com,progress=100%25"


def test_mask_emails_accumulates_across_depths() -> None:
    assert _mask_emails("alice%40example.com bob%2540example.com") == (
        "a***@example.com b***@example.com"
    )


@pytest.mark.parametrize("value", ["%ZZ", "%4", "100%", ""])
def test_mask_emails_leaves_invalid_escapes_alone(value: str) -> None:
    assert _mask_emails(value) == value


@pytest.mark.parametrize("level", [PiiLevel.BASIC, PiiLevel.SENSITIVE])
@pytest.mark.parametrize("surface", sorted(_SURFACES))
@pytest.mark.parametrize("second", sorted(_SECOND))
@pytest.mark.parametrize("layers", range(1, 9))
def test_scrub_event_masks_a_deep_path_email_beside_another(
    layers: int, second: str, surface: str, level: PiiLevel
) -> None:
    url = f"{_BASE}/u/{_SECOND[second]}/{_deep_at(layers)}/p"
    out = config.scrub_event(_SURFACES[surface](url), None, level, "salt")
    assert not _readable(out)
    assert not _readable(out, "bob@example.com")
    assert not _readable(out, "carol@example.com")


@pytest.mark.parametrize("level", [PiiLevel.BASIC, PiiLevel.SENSITIVE])
@pytest.mark.parametrize("layers", [1, 2, 3])
def test_scrub_event_shallow_path_emails_stay_masked_in_place(layers: int, level: PiiLevel) -> None:
    url = f"{_BASE}/u/bob@example.com/{_deep_at(layers)}/p"
    out = config.scrub_event({"request": {"url": url}}, None, level, "salt")
    assert out["request"]["url"] == f"{_BASE}/u/b***@example.com/a***@example.com/p"


@pytest.mark.parametrize("level", [PiiLevel.BASIC, PiiLevel.SENSITIVE])
@pytest.mark.parametrize("layers", [4, 5])
def test_scrub_event_deep_path_email_beside_another_redacts_the_path(
    layers: int, level: PiiLevel
) -> None:
    url = f"{_BASE}/u/bob@example.com/{_deep_at(layers)}/p"
    out = config.scrub_event({"request": {"url": url}}, None, level, "salt")
    assert out["request"]["url"] == f"{_BASE}/[Filtered]"


@pytest.mark.parametrize("level", [PiiLevel.BASIC, PiiLevel.SENSITIVE])
@pytest.mark.parametrize("layers", range(4, 9))
def test_scrub_event_deep_path_email_alone_is_redacted(layers: int, level: PiiLevel) -> None:
    url = f"{_BASE}/u/x/{_deep_at(layers)}/p"
    out = config.scrub_event({"request": {"url": url}}, None, level, "salt")
    assert "[Filtered]" in out["request"]["url"]
    assert not _readable(out)


@pytest.mark.parametrize("level", [PiiLevel.BASIC, PiiLevel.SENSITIVE])
@pytest.mark.parametrize("with_path_email", [False, True])
@pytest.mark.parametrize("layers", range(1, 9))
def test_scrub_event_deep_query_email_stays_masked(
    layers: int, with_path_email: bool, level: PiiLevel
) -> None:
    segment = "bob@example.com" if with_path_email else "x"
    url = f"{_BASE}/u/{segment}/p?next={_enc(_DEEP, layers)}"
    out = config.scrub_event({"request": {"url": url}}, None, level, "salt")
    assert not _readable(out)


@pytest.mark.parametrize("level", [PiiLevel.BASIC, PiiLevel.SENSITIVE])
@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("/u/bob@example.com/%ZZ", "/u/b***@example.com/%ZZ"),
        ("/u/bob@example.com/progress=100%25", "/u/b***@example.com/progress=100%25"),
        ("/u/bob@example.com/progress=100%2525", "/u/b***@example.com/progress=100%2525"),
        ("/u/bob@example.com/a%252525252Fb", "/u/b***@example.com/a%252525252Fb"),
        ("/@alice/x%2525/bob@example.com", "/@alice/x%2525/b***@example.com"),
        (
            "/@alice/bob%40example.com/progress=100%2525",
            "/@alice/b***@example.com/progress=100%2525",
        ),
    ],
)
def test_scrub_event_keeps_non_email_encoded_path_text(
    path: str, expected: str, level: PiiLevel
) -> None:
    out = config.scrub_event({"request": {"url": _BASE + path}}, None, level, "salt")
    assert out["request"]["url"] == _BASE + expected


# --- The keep-mode fallback checks the decoded path for any remaining address ---

_MORE_SURFACES: Dict[str, Callable[[str], Dict[str, Any]]] = {
    "extra": lambda u: {"extra": {"link": u}},
    "tags": lambda u: {"tags": {"link": u}},
    "contexts": lambda u: {"contexts": {"app": {"link": u}}},
    "span_http_url": lambda u: {
        "type": "transaction",
        "spans": [{"op": "http.client", "data": {"http.url": u}}],
    },
    "frame_vars": lambda u: {
        "exception": {
            "values": [
                {
                    "type": "ValueError",
                    "value": "x",
                    "stacktrace": {"frames": [{"function": "f", "vars": {"next_url": u}}]},
                }
            ]
        }
    },
}
_ALL_SURFACES = {**_SURFACES, **_MORE_SURFACES}


def _leaves(obj: Any) -> Iterator[str]:
    if isinstance(obj, str):
        yield obj
    elif isinstance(obj, dict):
        for key, val in obj.items():
            yield from _leaves(key)
            yield from _leaves(val)
    elif isinstance(obj, (list, tuple, set, frozenset)):
        for val in obj:
            yield from _leaves(val)


def _readable_12(out: Any, needle: str = _DEEP) -> bool:
    """True when ``needle`` is in any string leaf of ``out`` after decoding up to 12 layers."""
    for leaf in _leaves(out):
        for _ in range(13):
            if needle in leaf.lower():
                return True
            leaf = unquote(leaf)
    return False


def _pct(char: str, layers: int) -> str:
    """``char`` percent-encoded ``layers`` times, letters included (``quote`` keeps those)."""
    return _enc(f"%{ord(char):02X}", layers - 1) if layers else char


def _deep_domain(layers: int) -> str:
    """``alice@example.com`` with ``@`` visible and the domain's first letter encoded."""
    return "alice@" + _pct("e", layers) + "xample.com"


_LAYERS = [MAX_DECODE_PASSES - 2, MAX_DECODE_PASSES - 1, MAX_DECODE_PASSES, MAX_DECODE_PASSES + 1]
_MARKERS = ["%2A%2A%2A@", "%5BFiltered%5D@", "*%2A*@"]


def _shapes(layers: int) -> Dict[str, List[str]]:
    deep_local = "al" + _pct("i", layers) + _deep_domain(layers)[3:]
    shapes = {
        f"marker{i}": [m, "bob@example.com", _deep_at(layers)] for i, m in enumerate(_MARKERS)
    }
    shapes["visible_at"] = ["bob@example.com", _deep_domain(layers)]
    shapes["visible_at_deep_local"] = ["bob@example.com", deep_local]
    return shapes


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("shape", sorted(_shapes(1)))
@pytest.mark.parametrize("layers", _LAYERS)
def test_keep_mode_hides_an_address_behind_a_marker_or_visible_at(
    layers: int, shape: str, reverse: bool
) -> None:
    segments = _shapes(layers)[shape]
    path = "/u/" + "/".join(reversed(segments) if reverse else segments)
    assert not _readable_12(_mask_emails(path, redact_on_exhaust=False))


@pytest.mark.parametrize("level", [PiiLevel.BASIC, PiiLevel.SENSITIVE])
@pytest.mark.parametrize("surface", sorted(_ALL_SURFACES))
@pytest.mark.parametrize("shape", ["mixed", "marker0", "marker1", "visible_at"])
@pytest.mark.parametrize("layers", [MAX_DECODE_PASSES - 1, MAX_DECODE_PASSES])
def test_scrub_event_hides_a_deep_path_address_on_every_surface(
    layers: int, shape: str, surface: str, level: PiiLevel
) -> None:
    if shape == "mixed":
        segments = ["bob@example.com", _deep_at(layers)]
    else:
        segments = _shapes(layers)[shape]
    url = f"{_BASE}/u/" + "/".join(segments) + "/p"
    out = config.scrub_event(_ALL_SURFACES[surface](url), None, level, "salt")
    assert not _readable_12(out)
    assert not _readable_12(out, "bob@example.com")


@pytest.mark.parametrize("level", [PiiLevel.BASIC, PiiLevel.SENSITIVE])
@pytest.mark.parametrize(
    "path",
    [
        "/u/bob@example.com/a%252525252Fb",
        "/@alice/bob@example.com/a%252525252Fb",
        "/@scope/pkg/bob@example.com/a%252525252Fb",
        "/icons/@2x.png/bob@example.com/a%252525252Fb",
        "/u/bob@example.com/%ZZ/a%252525252Fb",
        "/u/bob@example.com/progress=100%25/a%252525252Fb",
        "/_matrix/r0/profile/%40alice%3Amatrix.example.org/bob@example.com/a%252525252Fb",
    ],
)
def test_keep_mode_masked_placeholder_is_not_an_address(path: str, level: PiiLevel) -> None:
    # The escape exhausts the decode cap, so the fallback runs; its decoded form holds
    # ``b***@example.com``, a placeholder, so the path is masked in place, not redacted.
    expected = path.replace("bob@example.com", "b***@example.com")
    assert _mask_emails(path, redact_on_exhaust=False) == expected
    out = config.scrub_event({"request": {"url": _BASE + path}}, None, level, "salt")
    assert out["request"]["url"] == _BASE + expected


def test_keep_mode_never_leaves_an_address_readable_seeded() -> None:
    rng = random.Random(340)
    benign = ["u", "@handle", "@scope", "pkg", "@2x.png", "%20", "a%2Fb", "%ZZ", "100%25"]
    benign += _MARKERS + ["%252A%252A%252A@", "***@", "b***@example.com", "%40", "%2540"]
    seconds = ["bob@example.com", "bob%40example.com", "bob%2540example.com"]

    def target() -> str:
        out = []
        for char in _DEEP:
            depth = rng.randint(0, 7) if char == "@" else rng.choice([0, 0, 1, 2, 3, 4, 5, 6])
            out.append(_pct(char, depth))
        return "".join(out)

    failures = []
    for i in range(400):
        segs = [rng.choice(benign) for _ in range(rng.randint(0, 3))]
        segs += [target(), rng.choice(seconds)]
        rng.shuffle(segs)
        path = "/" + "/".join(segs)
        keep = _mask_emails(path, redact_on_exhaust=False)
        level = (PiiLevel.BASIC, PiiLevel.SENSITIVE)[i % 2]
        out = config.scrub_event({"request": {"url": _BASE + path}}, None, level, "salt")
        if any(_readable_12(v, n) for v in (keep, out) for n in (_DEEP, "bob@example.com")):
            failures.append(path)
    assert failures == []
