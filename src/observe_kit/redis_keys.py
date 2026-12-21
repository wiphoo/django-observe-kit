"""The one rule for what may be recorded from a Redis key (stdlib only).

Keys and arguments are never recorded. The only exception is an opt-in, plain-word key
prefix (``session`` from ``session:abc123``) for commands whose first argument is a key.
"""

from __future__ import annotations

import re
from typing import Optional

_KEY_FIRST = frozenset(
    "GET SET SETEX SETNX GETDEL GETEX INCR INCRBY DECR DECRBY APPEND MGET DEL UNLINK EXISTS "
    "EXPIRE PEXPIRE TTL PTTL PERSIST TYPE HGET HSET HGETALL HMGET HDEL HINCRBY LPUSH RPUSH "
    "LPOP RPOP LRANGE LLEN SADD SREM SMEMBERS SISMEMBER SCARD ZADD ZREM ZRANGE ZSCORE ZCARD "
    "ZINCRBY XADD XLEN XRANGE".split()
)
_VERSION = re.compile(r":\d+:")
_PREFIX = re.compile(r"[A-Za-z][A-Za-z0-9_.-]{0,31}")
_LABEL = re.compile(r"[A-Z][A-Z0-9._ -]{0,31}")

_enabled = False


def set_key_prefix_enabled(enabled: bool) -> None:
    global _enabled
    _enabled = enabled


def key_prefix_enabled() -> bool:
    return _enabled


def _text(value: object) -> Optional[str]:
    if isinstance(value, bytes):
        try:
            return value.decode("utf-8")
        except UnicodeDecodeError:
            return None
    return value if isinstance(value, str) else None


def safe_key_prefix(command: str, key: object) -> Optional[str]:
    if command.upper() not in _KEY_FIRST:
        return None
    text = _text(key)
    if text is None:
        return None
    m = _VERSION.match(text)
    if m:
        text = text[m.end() :]
    prefix, sep, _ = text.partition(":")
    if sep and _PREFIX.fullmatch(prefix):
        return prefix
    return None


def command_label(command: object) -> str:
    text = _text(command)
    if text is not None:
        text = text.upper()
        if _LABEL.fullmatch(text):
            return text
    return "_OTHER"
