"""Characterization of every over-limit (decode-cap) caller of the Sentry scrub decode seam.

Pins the current output at 5, 6 and 7 percent-encoding layers (the cap is
``MAX_DECODE_PASSES = 5``) for a decoded email, a URL userinfo credential and a
hidden query, across each caller that reacts to an exhausted decode:
``_mask_emails`` (``redact_on_exhaust``), ``_fragment_carries_pii``, ``_rule_key``,
``_outer_scrub_handles`` and the whole-event surfaces that reach
``_repair_url``, ``_scrub_url``, ``_scrub_hidden_encoded_urls``, ``_scrub_url_if_carries``
and the free-text query-run scrubber. Written before the exhaustion-policy
refactor (#95, slice 1) so it must stay green, unmodified, across it.
"""

from __future__ import annotations

from typing import Any, Dict
from urllib.parse import quote

import pytest

from observe_kit.pii_rules import PiiLevel
from observe_kit.sentry import config
from observe_kit.sentry.scrub.emails import _mask_emails


def _enc(value: str, layers: int) -> str:
    for _ in range(layers):
        value = quote(value, safe="")
    return value


_PAYLOADS = {
    "email": lambda n: "alice" + _enc("@", n) + "example.com",
    "userinfo": lambda n: "https://user:pw" + _enc("@", n) + "host.example/p",
    "query": lambda n: "https://h.example/p" + _enc("?", n) + "phone" + _enc("=", n) + "0812345678",
}
_SURFACES = {
    "url": lambda v: {"request": {"url": v}},
    "qs_value": lambda v: {"request": {"query_string": "x=" + v}},
    "qs_key": lambda v: {"request": {"query_string": v + "=1"}},
    "message": lambda v: {"message": "see " + v + " ok"},
    "message_query_run": lambda v: {"message": "GET /s?" + v},
    "url_fragment": lambda v: {"request": {"url": "https://h.example/p#" + v}},
    "extra": lambda v: {"extra": {"note": v}},
}
_DIRECT = {
    "mask_emails": lambda v: _mask_emails(v),
    "mask_emails_keep": lambda v: _mask_emails(v, redact_on_exhaust=False),
    "fragment_carries_pii": config._fragment_carries_pii,
    "rule_key": config._rule_key,
    "outer_scrub_handles": config._outer_scrub_handles,
}

_EXPECTED: Dict[Any, Any] = {
    ("direct", 5, "email", "mask_emails"): "[Filtered]",
    ("direct", 5, "email", "mask_emails_keep"): "[Filtered]",
    ("direct", 5, "email", "fragment_carries_pii"): True,
    ("direct", 5, "email", "rule_key"): "alice@example.com",
    ("direct", 5, "email", "outer_scrub_handles"): False,
    ("event", 5, "email", "url"): {"request": {"url": "[Filtered]"}},
    ("event", 5, "email", "qs_value"): {"request": {"query_string": "x=%5BFiltered%5D"}},
    ("event", 5, "email", "qs_key"): {"request": {"query_string": "%5BFiltered%5D=1"}},
    ("event", 5, "email", "message"): {"message": "[Filtered]"},
    ("event", 5, "email", "message_query_run"): {"message": "[Filtered]"},
    ("event", 5, "email", "url_fragment"): {"request": {"url": "https://h.example/p#[Filtered]"}},
    ("event", 5, "email", "extra"): {"extra": {"note": "[Filtered]"}},
    ("direct", 5, "userinfo", "mask_emails"): "[Filtered]",
    ("direct", 5, "userinfo", "mask_emails_keep"): "[Filtered]",
    ("direct", 5, "userinfo", "fragment_carries_pii"): True,
    ("direct", 5, "userinfo", "rule_key"): "https://user:pw@host.example/p",
    ("direct", 5, "userinfo", "outer_scrub_handles"): True,
    ("event", 5, "userinfo", "url"): {"request": {"url": "https://[Filtered]@host.example/p"}},
    ("event", 5, "userinfo", "qs_value"): {"request": {"query_string": "x=***"}},
    ("event", 5, "userinfo", "qs_key"): {"request": {"query_string": "***=1"}},
    ("event", 5, "userinfo", "message"): {"message": "see https://[Filtered]@host.example/p ok"},
    ("event", 5, "userinfo", "message_query_run"): {
        "message": "GET /s?https://[Filtered]@host.example/p"
    },
    ("event", 5, "userinfo", "url_fragment"): {
        "request": {"url": "https://h.example/p#[Filtered]"}
    },
    ("event", 5, "userinfo", "extra"): {"extra": {"note": "https://[Filtered]@host.example/p"}},
    (
        "direct",
        5,
        "query",
        "mask_emails",
    ): "https://h.example/p%252525253Fphone%252525253D0812345678",
    (
        "direct",
        5,
        "query",
        "mask_emails_keep",
    ): "https://h.example/p%252525253Fphone%252525253D0812345678",
    ("direct", 5, "query", "fragment_carries_pii"): True,
    ("direct", 5, "query", "rule_key"): "https://h.example/p?phone=0812345678",
    ("direct", 5, "query", "outer_scrub_handles"): True,
    ("event", 5, "query", "url"): {"request": {"url": "https://h.example/p?phone=08%2A%2A%2A"}},
    ("event", 5, "query", "qs_value"): {
        "request": {"query_string": "x=https%3A%2F%2Fh.example%2Fp%3Fphone%3D08%252A%252A%252A"}
    },
    ("event", 5, "query", "qs_key"): {
        "request": {"query_string": "https%3A%2F%2Fh.example%2Fp%3Fphone%3D08%252A%252A%252A"}
    },
    ("event", 5, "query", "message"): {"message": "see https://h.example/p?phone=08%2A%2A%2A ok"},
    ("event", 5, "query", "message_query_run"): {
        "message": "GET /s?https%3A%2F%2Fh.example%2Fp%3Fphone%3D08%252A%252A%252A"
    },
    ("event", 5, "query", "url_fragment"): {"request": {"url": "https://h.example/p#[Filtered]"}},
    ("event", 5, "query", "extra"): {"extra": {"note": "https://h.example/p?phone=08%2A%2A%2A"}},
    ("direct", 6, "email", "mask_emails"): "[Filtered]",
    ("direct", 6, "email", "mask_emails_keep"): "[Filtered]",
    ("direct", 6, "email", "fragment_carries_pii"): True,
    ("direct", 6, "email", "rule_key"): None,
    ("direct", 6, "email", "outer_scrub_handles"): False,
    ("event", 6, "email", "url"): {"request": {"url": "[Filtered]"}},
    ("event", 6, "email", "qs_value"): {"request": {"query_string": "x=%5BFiltered%5D"}},
    ("event", 6, "email", "qs_key"): {"request": {"query_string": "%5BFiltered%5D=1"}},
    ("event", 6, "email", "message"): {"message": "[Filtered]"},
    ("event", 6, "email", "message_query_run"): {"message": "GET /s?%5BFiltered%5D="},
    ("event", 6, "email", "url_fragment"): {"request": {"url": "[Filtered]"}},
    ("event", 6, "email", "extra"): {"extra": {"note": "[Filtered]"}},
    ("direct", 6, "userinfo", "mask_emails"): "[Filtered]",
    ("direct", 6, "userinfo", "mask_emails_keep"): "[Filtered]",
    ("direct", 6, "userinfo", "fragment_carries_pii"): True,
    ("direct", 6, "userinfo", "rule_key"): None,
    ("direct", 6, "userinfo", "outer_scrub_handles"): True,
    ("event", 6, "userinfo", "url"): {"request": {"url": "[Filtered]"}},
    ("event", 6, "userinfo", "qs_value"): {"request": {"query_string": "x=***"}},
    ("event", 6, "userinfo", "qs_key"): {"request": {"query_string": "***=1"}},
    ("event", 6, "userinfo", "message"): {"message": "see [Filtered] ok"},
    ("event", 6, "userinfo", "message_query_run"): {"message": "GET /s?[Filtered]"},
    ("event", 6, "userinfo", "url_fragment"): {"request": {"url": "[Filtered]"}},
    ("event", 6, "userinfo", "extra"): {"extra": {"note": "[Filtered]"}},
    ("direct", 6, "query", "mask_emails"): "[Filtered]",
    ("direct", 6, "query", "mask_emails_keep"): "[Filtered]",
    ("direct", 6, "query", "fragment_carries_pii"): True,
    ("direct", 6, "query", "rule_key"): None,
    ("direct", 6, "query", "outer_scrub_handles"): True,
    ("event", 6, "query", "url"): {"request": {"url": "[Filtered]"}},
    ("event", 6, "query", "qs_value"): {
        "request": {"query_string": "x=https%3A%2F%2Fh.example%2Fp%3Fphone%3D08%252A%252A%252A"}
    },
    ("event", 6, "query", "qs_key"): {
        "request": {"query_string": "https%3A%2F%2Fh.example%2Fp%3Fphone%3D08%252A%252A%252A"}
    },
    ("event", 6, "query", "message"): {"message": "see https://h.example/p[Filtered] ok"},
    ("event", 6, "query", "message_query_run"): {"message": "GET /s?https://h.example/p[Filtered]"},
    ("event", 6, "query", "url_fragment"): {"request": {"url": "[Filtered]"}},
    ("event", 6, "query", "extra"): {"extra": {"note": "[Filtered]"}},
    ("direct", 7, "email", "mask_emails"): "[Filtered]",
    ("direct", 7, "email", "mask_emails_keep"): "[Filtered]",
    ("direct", 7, "email", "fragment_carries_pii"): True,
    ("direct", 7, "email", "rule_key"): None,
    ("direct", 7, "email", "outer_scrub_handles"): True,
    ("event", 7, "email", "url"): {"request": {"url": "[Filtered]"}},
    ("event", 7, "email", "qs_value"): {"request": {"query_string": "x=%5BFiltered%5D"}},
    ("event", 7, "email", "qs_key"): {"request": {"query_string": "%5BFiltered%5D=%5BFiltered%5D"}},
    ("event", 7, "email", "message"): {"message": "[Filtered]"},
    ("event", 7, "email", "message_query_run"): {"message": "GET /s?%5BFiltered%5D=%5BFiltered%5D"},
    ("event", 7, "email", "url_fragment"): {"request": {"url": "[Filtered]"}},
    ("event", 7, "email", "extra"): {"extra": {"note": "[Filtered]"}},
    ("direct", 7, "userinfo", "mask_emails"): "[Filtered]",
    ("direct", 7, "userinfo", "mask_emails_keep"): "[Filtered]",
    ("direct", 7, "userinfo", "fragment_carries_pii"): True,
    ("direct", 7, "userinfo", "rule_key"): None,
    ("direct", 7, "userinfo", "outer_scrub_handles"): True,
    ("event", 7, "userinfo", "url"): {"request": {"url": "[Filtered]"}},
    ("event", 7, "userinfo", "qs_value"): {"request": {"query_string": "x=%5BFiltered%5D"}},
    ("event", 7, "userinfo", "qs_key"): {
        "request": {"query_string": "%5BFiltered%5D=%5BFiltered%5D"}
    },
    ("event", 7, "userinfo", "message"): {"message": "see [Filtered] ok"},
    ("event", 7, "userinfo", "message_query_run"): {"message": "GET /s?[Filtered]"},
    ("event", 7, "userinfo", "url_fragment"): {"request": {"url": "[Filtered]"}},
    ("event", 7, "userinfo", "extra"): {"extra": {"note": "[Filtered]"}},
    ("direct", 7, "query", "mask_emails"): "[Filtered]",
    ("direct", 7, "query", "mask_emails_keep"): "[Filtered]",
    ("direct", 7, "query", "fragment_carries_pii"): True,
    ("direct", 7, "query", "rule_key"): None,
    ("direct", 7, "query", "outer_scrub_handles"): True,
    ("event", 7, "query", "url"): {"request": {"url": "[Filtered]"}},
    ("event", 7, "query", "qs_value"): {"request": {"query_string": "x=%5BFiltered%5D"}},
    ("event", 7, "query", "qs_key"): {"request": {"query_string": "%5BFiltered%5D=%5BFiltered%5D"}},
    ("event", 7, "query", "message"): {"message": "see https://h.example/p[Filtered] ok"},
    ("event", 7, "query", "message_query_run"): {"message": "GET /s?https://h.example/p[Filtered]"},
    ("event", 7, "query", "url_fragment"): {"request": {"url": "[Filtered]"}},
    ("event", 7, "query", "extra"): {"extra": {"note": "[Filtered]"}},
}


@pytest.mark.parametrize(("kind", "layers", "payload", "surface"), list(_EXPECTED))
def test_over_limit_behaviour_is_pinned(kind: str, layers: int, payload: str, surface: str) -> None:
    value = _PAYLOADS[payload](layers)
    if kind == "direct":
        actual = _DIRECT[surface](value)
    else:
        actual = config.scrub_event(_SURFACES[surface](value), None, PiiLevel.SENSITIVE, "salt")
    assert actual == _EXPECTED[(kind, layers, payload, surface)]


@pytest.mark.parametrize("layers", [5, 6, 7])
@pytest.mark.parametrize("surface", list(_SURFACES))
def test_no_over_limit_payload_leaks_through_any_surface(layers: int, surface: str) -> None:
    for payload, secret in (("email", "alice"), ("userinfo", "pw"), ("query", "0812345678")):
        value = _PAYLOADS[payload](layers)
        out = repr(config.scrub_event(_SURFACES[surface](value), None, PiiLevel.SENSITIVE, "salt"))
        assert secret not in out
