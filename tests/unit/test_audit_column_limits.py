"""audit() must not lose the row over a value PostgreSQL rejects.

SQLite ignores ``varchar(n)`` and accepts NUL, so these tests assert what is
stored instead of relying on the database to raise.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterator
from typing import Any

import pytest
from django.test import RequestFactory

from observe_kit.audit.models import AuditLog
from observe_kit.audit.utils import audit
from observe_kit.context import reset_request_context
from observe_kit.pii_rules import PiiConfig, get_pii_config, set_pii_config


def _limit(name: str) -> int:
    return int(AuditLog._meta.get_field(name).max_length)


@pytest.fixture(autouse=True)
def _reset() -> Iterator[None]:
    original = get_pii_config()
    reset_request_context()
    yield
    reset_request_context()
    set_pii_config(original)


def _stored(**kwargs: Any) -> AuditLog:
    entry = audit(action="x", **kwargs)
    entry.refresh_from_db()
    return entry


@pytest.mark.parametrize("level", ["NONE", "BASIC"])
def test_over_long_user_agent_is_cut_to_the_column(level: str) -> None:
    set_pii_config(PiiConfig({"audit": level}))
    # Astral characters count as one each, like varchar(n); none is split.
    value = "\U0001f600" * (_limit("user_agent") + 1)

    entry = _stored(request=RequestFactory().get("/", HTTP_USER_AGENT=value))

    assert entry.user_agent == value[: _limit("user_agent")]


def test_over_long_remote_addr_is_cut_to_the_column() -> None:
    # ipaddress accepts an IPv6 zone id of any length, so this passes XFF validation.
    value = "fe80::1%" + "a" * 100

    entry = _stored(request=RequestFactory().get("/", REMOTE_ADDR=value))

    assert entry.remote_addr == value[: _limit("remote_addr")]


def test_sensitive_hashes_are_of_the_whole_value_and_not_cut() -> None:
    set_pii_config(PiiConfig({"audit": "SENSITIVE"}))
    agent = "a" * 1000
    addr = "fe80::1%" + "a" * 100

    entry = _stored(request=RequestFactory().get("/", HTTP_USER_AGENT=agent, REMOTE_ADDR=addr))

    assert entry.user_agent == hashlib.sha256(agent.encode()).hexdigest()
    assert entry.remote_addr == hashlib.sha256(addr.encode()).hexdigest()


def test_cut_happens_after_operator_mask_rule(observe_kit_settings: Any) -> None:
    secret = "s3cret" * 100

    with observe_kit_settings({"EXTRA_MASK_FIELDS": ["user_agent"]}):
        entry = _stored(request=RequestFactory().get("/", HTTP_USER_AGENT=secret))

    assert entry.user_agent == "s3***"


def test_cut_applies_to_a_long_masked_value(observe_kit_settings: Any) -> None:
    domain = ".".join(["d" * 60] * 6) + ".com"

    with observe_kit_settings({"EXTRA_MASK_FIELDS": ["user_agent"]}):
        entry = _stored(request=RequestFactory().get("/", HTTP_USER_AGENT=f"alice@{domain}"))

    assert entry.user_agent == f"a***@{domain}"[: _limit("user_agent")]


@pytest.mark.parametrize("level", ["NONE", "BASIC", "SENSITIVE"])
@pytest.mark.parametrize("bad", ["\x00", "\ud800", "\udfff"])
def test_unstorable_characters_are_replaced(level: str, bad: str) -> None:
    set_pii_config(PiiConfig({"audit": level}))
    dirty = f"a{bad}b"
    request = RequestFactory().get("/", HTTP_USER_AGENT=dirty, REMOTE_ADDR=dirty)

    entry = _stored(
        request=request,
        extra={dirty: [dirty, {"k": (dirty,)}], "email": dirty},
        before={"v": dirty},
        after={"v": dirty},
    )

    stored = json.dumps([entry.user_agent, entry.remote_addr, entry.extra], ensure_ascii=False)
    assert "\\u0000" not in stored
    assert not any("\ud800" <= char <= "\udfff" for char in stored)
    clean = "a�b"
    assert entry.extra[clean] == [clean, {"k": [clean]}]
    assert entry.extra["_before"] == entry.extra["_after"] == {"v": clean}
    if level != "SENSITIVE":
        assert entry.user_agent == entry.remote_addr == clean


@pytest.mark.parametrize("level", ["NONE", "BASIC"])
def test_non_finite_floats_are_stored_as_strings(level: str) -> None:
    set_pii_config(PiiConfig({"audit": level}))

    entry = _stored(extra={"v": [float("nan"), float("inf"), float("-inf"), 1.5]})

    assert entry.extra == {"v": ["nan", "inf", "-inf", 1.5]}
