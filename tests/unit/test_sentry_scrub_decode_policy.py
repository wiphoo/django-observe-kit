"""The shared exhaustion policy helpers in ``scrub.decode`` (#95)."""

from __future__ import annotations

from observe_kit.sentry.scrub.decode import (
    MAX_DECODE_PASSES,
    decode_or_none,
    decode_scan,
    scan_exhausted,
)


def _layers(n: int) -> str:
    return "%" + "25" * (n - 1) + "40"  # ``@`` under n layers


def test_decode_or_none_decodes_within_the_cap() -> None:
    assert decode_or_none(_layers(MAX_DECODE_PASSES)) == "@"
    assert decode_or_none("plain") == "plain"


def test_decode_or_none_is_none_once_the_cap_is_spent() -> None:
    assert decode_or_none(_layers(MAX_DECODE_PASSES + 1)) is None


def test_scan_exhausted_matches_decode_scan_cap() -> None:
    for n, expected in ((MAX_DECODE_PASSES, False), (MAX_DECODE_PASSES + 1, True)):
        decoded, _, capped = decode_scan(_layers(n), lambda v: False)
        assert scan_exhausted(decoded, capped) is expected
