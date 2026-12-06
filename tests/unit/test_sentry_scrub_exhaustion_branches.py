"""Behavioural pin for the decode-cap exhaustion branch in ``_scrub_url_if_carries`` (#95)."""

from __future__ import annotations

from urllib.parse import quote

import pytest

from observe_kit.pii_rules import PiiLevel
from observe_kit.sentry import config
from observe_kit.sentry.scrub.decode import MAX_DECODE_PASSES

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
