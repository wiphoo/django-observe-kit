"""Behavioural pin for the decode-cap exhaustion branch in ``_scrub_url_if_carries`` (#95)."""

from __future__ import annotations

import json
from typing import Any, Callable, Dict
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
