"""A custom ``extra.*`` key listed in ``EXTRA_HASH_FIELDS`` is hashed exactly once (#100)."""

from __future__ import annotations

from observe_kit.pii_rules import PiiLevel
from observe_kit.sentry import config


def test_custom_extra_key_in_extra_hash_is_hashed_once() -> None:
    event = {"extra": {"tenant_note": "acme-corp", "other": "keep"}}
    out = config.scrub_event(
        event, None, PiiLevel.SENSITIVE, "salt", extra_hash=frozenset({"tenant_note"})
    )
    once = config._hash_value("acme-corp", "salt")
    assert out["extra"]["tenant_note"] == once
    assert out["extra"]["tenant_note"] != config._hash_value(once, "salt")
    assert out["extra"]["other"] == "keep"
