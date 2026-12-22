from __future__ import annotations

from collections.abc import Iterator

import pytest

from observe_kit.redis_keys import (
    command_label,
    key_prefix_enabled,
    safe_key_prefix,
    set_key_prefix_enabled,
)


@pytest.fixture(autouse=True)
def _reset_flag() -> Iterator[None]:
    set_key_prefix_enabled(False)
    yield
    set_key_prefix_enabled(False)


@pytest.mark.parametrize(
    "command,key,expected",
    [
        ("GET", "session:abc123", "session"),
        ("get", b"session:abc123", "session"),
        ("SET", ":1:session:abc", "session"),  # Django's default "prefix:version:" form
        ("GET", "jane@example.com", None),  # no colon
        ("GET", "jane@example.com:cart", None),  # prefix is not a plain word
        ("GET", "a" * 33 + ":x", None),
        ("GET", b"\xff:x", None),
        ("GET", 5, None),
        ("AUTH", "pass:word", None),
        ("HELLO", "x:y", None),
        ("CONFIG", "x:y", None),
        ("EVAL", "return:1", None),
        ("NOSUCHCOMMAND", "session:abc", None),
    ],
)
def test_safe_key_prefix(command: str, key: object, expected: str | None) -> None:
    assert safe_key_prefix(command, key) == expected


@pytest.mark.parametrize("command", ["AUTH", "HELLO", "CONFIG", "EVAL"])
def test_sensitive_commands_never_yield_prefix_even_when_enabled(command: str) -> None:
    set_key_prefix_enabled(True)
    assert key_prefix_enabled() is True
    assert safe_key_prefix(command, "x:y") is None
    assert safe_key_prefix("GET", "session:abc") == "session"


def test_flag_defaults_off() -> None:
    assert key_prefix_enabled() is False


def test_command_label() -> None:
    assert command_label("get") == "GET"
    assert command_label(b"set") == "SET"
    assert command_label("CONFIG GET") == "CONFIG GET"
    assert command_label("config") == "CONFIG"
    assert command_label("xgroup create") == "XGROUP CREATE"
    assert command_label("jane@example.com") == "_OTHER"
    assert command_label(None) == "_OTHER"


@pytest.mark.parametrize(
    ("command", "label"),
    [
        ("SET usersmith v", "SET"),
        ("get  usersmith", "GET"),
        ("CONFIG GET maxmemory", "CONFIG GET"),
        ("CLIENT SETNAME jane", "CLIENT SETNAME"),
        (b"HSET user:jane f v", "HSET"),
        ("CONFIG jane@example.com", "CONFIG"),
        ("CLIENT jane", "CLIENT"),
        ("OBJECT ? ?", "OBJECT"),
        ("jane@example.com GET", "_OTHER"),
    ],
)
def test_command_label_keeps_command_words_only(command: object, label: str) -> None:
    assert command_label(command) == label
