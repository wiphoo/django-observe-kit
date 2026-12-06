"""Safety net for the single-walk scrubber refactor (#100).

Pins behaviour of ``config.scrub_event`` that the separate traversal passes own, so the
refactor to one walk cannot silently change it.
"""

from __future__ import annotations

from typing import Any, Dict, Optional

from observe_kit.pii_rules import PiiLevel
from observe_kit.sentry import config

SENSITIVE = PiiLevel.SENSITIVE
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
