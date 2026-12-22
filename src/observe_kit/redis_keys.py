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
_LABEL = re.compile(r"[A-Z][A-Z0-9._-]{0,31}")
# Container commands and the subcommands kept as their second word (``CONFIG GET``).
_SUBCOMMANDS = {
    name: frozenset(subs.split())
    for name, subs in {
        "ACL": "CAT DELUSER DRYRUN GENPASS GETUSER LIST LOAD LOG SAVE SETUSER USERS WHOAMI",
        "CLIENT": "CACHING GETNAME GETREDIR ID INFO KILL LIST NO-EVICT NO-TOUCH PAUSE REPLY "
        "SETINFO SETNAME TRACKING TRACKINGINFO UNBLOCK UNPAUSE",
        "CLUSTER": "ADDSLOTS ADDSLOTSRANGE COUNT-FAILURE-REPORTS COUNTKEYSINSLOT DELSLOTS "
        "DELSLOTSRANGE FAILOVER FORGET GETKEYSINSLOT INFO KEYSLOT LINKS MEET MYID MYSHARDID "
        "NODES REPLICAS REPLICATE RESET SAVECONFIG SETSLOT SHARDS SLOTS",
        "COMMAND": "COUNT DOCS GETKEYS GETKEYSANDFLAGS INFO LIST",
        "CONFIG": "GET SET RESETSTAT REWRITE",
        "FUNCTION": "DELETE DUMP FLUSH KILL LIST LOAD RESTORE STATS",
        "LATENCY": "DOCTOR GRAPH HISTOGRAM HISTORY LATEST RESET",
        "MEMORY": "DOCTOR MALLOC-STATS PURGE STATS USAGE",
        "MODULE": "LIST LOAD LOADEX UNLOAD",
        "OBJECT": "ENCODING FREQ IDLETIME REFCOUNT",
        "PUBSUB": "CHANNELS NUMPAT NUMSUB SHARDCHANNELS SHARDNUMSUB",
        "SCRIPT": "DEBUG EXISTS FLUSH KILL LOAD",
        "SLOWLOG": "GET LEN RESET",
        "XGROUP": "CREATE CREATECONSUMER DELCONSUMER DESTROY SETID",
        "XINFO": "CONSUMERS GROUPS STREAM",
    }.items()
}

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


def safe_key_prefix(command: object, key: object) -> Optional[str]:
    """``session`` from ``session:abc123`` for a key-first ``command``, else ``None``.

    ``command`` must be the bare command name as given: a combined string such as
    ``"SET session:abc"`` (whose next argument is a value) gives ``None``.
    """
    if not isinstance(command, str) or command.upper() not in _KEY_FIRST:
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
    """The command name in upper case, without arguments: ``SET``, ``CONFIG GET``.

    redis-py splits a first argument such as ``"SET usersmith v"`` into words, so only the
    first word is kept, plus a known subcommand of a container command. A first word that
    is not a plain command name gives ``_OTHER``.
    """
    text = _text(command)
    words = text.upper().split() if text is not None else []
    if not words or not _LABEL.fullmatch(words[0]):
        return "_OTHER"
    if len(words) > 1 and words[1] in _SUBCOMMANDS.get(words[0], ()):
        return f"{words[0]} {words[1]}"
    return words[0]
