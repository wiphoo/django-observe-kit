"""Sentry events carry no Redis key names."""

from __future__ import annotations

import json
from typing import Any, Dict, List

import pytest

from observe_kit.redis_keys import set_key_prefix_enabled
from observe_kit.sentry.config import scrub_event


@pytest.fixture(autouse=True)
def _reset_flag() -> Any:
    set_key_prefix_enabled(False)
    yield
    set_key_prefix_enabled(False)


def test_prefix_kept_when_enabled() -> None:
    set_key_prefix_enabled(True)
    event = {
        "breadcrumbs": {
            "values": [
                {
                    "category": "redis",
                    "message": "SET 'session:tok123' [Filtered]",
                    "data": {"redis.key": "session:tok123"},
                }
            ]
        }
    }
    crumb = scrub_event(event)["breadcrumbs"]["values"][0]
    assert crumb["message"] == "SET session:[Filtered]"
    assert crumb["data"]["redis.key"] == "session:[Filtered]"


def test_prefix_dropped_by_default() -> None:
    event = {
        "breadcrumbs": [
            {"category": "redis", "message": "GET 'session:tok123'", "data": {"redis.key": "a:b"}}
        ]
    }
    crumb = scrub_event(event)["breadcrumbs"][0]
    assert crumb["message"] == "GET [Filtered]"
    assert crumb["data"]["redis.key"] == "[Filtered]"


def test_db_redis_span_fields() -> None:
    event = {
        "spans": [
            {
                "op": "db.redis",
                "description": "GET 'session:tok123'",
                "tags": {"redis.key": "session:tok123", "redis.command": "GET"},
                "data": {"db.query.text": "GET session:tok123", "db.redis.key": b"session:tok123"},
            },
            {
                "op": "db.redis",
                "description": "redis.pipeline.execute",
                "data": {
                    "redis.commands": {"count": 2, "first_ten": ["SET 'a:tok123' [Filtered]", 5]}
                },
            },
        ]
    }
    out = scrub_event(event)
    assert "tok123" not in json.dumps(out)
    assert out["spans"][1]["data"]["redis.commands"]["first_ten"] == [
        "SET [Filtered]",
        "[Filtered]",
    ]


def test_cache_span() -> None:
    event = {
        "spans": [
            {
                "op": "cache.get",
                "description": "session:tok123",
                "data": {"cache.key": ["session:tok123"]},
            }
        ]
    }
    out = scrub_event(event)
    assert "tok123" not in json.dumps(out)
    assert out["spans"][0]["description"] == "[Filtered]"


@pytest.mark.parametrize(
    "event",
    [
        {"breadcrumbs": 5},
        {"breadcrumbs": {"values": [None]}},
        {"spans": [{"op": 3}]},
        {"spans": [{"op": "db.redis", "description": None, "data": 1}]},
        {"spans": [{"op": "db.redis", "data": {"redis.commands": 7, "redis.key": object()}}]},
    ],
)
def test_odd_shapes_do_not_raise(event: Dict[str, Any]) -> None:
    scrub_event(event)


def test_real_sdk_events_carry_no_key() -> None:
    import fakeredis
    import sentry_sdk
    from sentry_sdk.transport import Transport

    from observe_kit.sentry.config import init_sentry

    payloads: List[Any] = []

    class Capture(Transport):
        def capture_envelope(self, envelope: Any) -> None:
            payloads.extend(i.payload.json for i in envelope.items)

    init_sentry(dsn="https://k@o1.ingest.sentry.io/1", environment="test", traces_sample_rate=1.0)
    sentry_sdk.get_client().transport = Capture({})  # type: ignore[arg-type]
    client = fakeredis.FakeRedis()
    with sentry_sdk.start_transaction(name="t"):
        client.set("session:jane-token-123", "v")
        client.get("session:jane-token-123")
        pipe = client.pipeline()
        pipe.set("session:jane-token-123", "a")
        pipe.get("other:jane-token-123")
        pipe.execute()
        sentry_sdk.capture_message("m")
    sentry_sdk.flush()
    sentry_sdk.get_client().close()

    dumped = json.dumps(payloads, default=str)
    assert "jane-token-123" not in dumped
    crumbs = [
        c["message"]
        for p in payloads
        for c in (p.get("breadcrumbs") or {}).get("values", [])
        if isinstance(p, dict)
    ]
    assert "SET [Filtered]" in crumbs
    assert any(p.get("type") == "transaction" for p in payloads)


@pytest.mark.parametrize(
    "event",
    [
        {"spans": [{"op": "db.redis", "description": b"GET sekret1", "data": "sekret1"}]},
        {"spans": [{"op": "db.redis", "tags": ["sekret1"], "data": {"redis.key": 7}}]},
        {"spans": [{"op": "db.redis", "data": {"redis.commands": {"first_ten": "GET sekret1"}}}]},
        {"breadcrumbs": [{"category": "redis", "message": ["sekret1"], "data": ["sekret1"]}]},
    ],
)
def test_odd_shapes_carry_no_key(event: Dict[str, Any]) -> None:
    assert "sekret1" not in json.dumps(scrub_event(event), default=str)
