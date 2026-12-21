"""Replace Redis key names in a Sentry event (stdlib + ``observe_kit.redis_keys`` only)."""

from __future__ import annotations

from typing import Any, Dict, Iterable, List

from observe_kit.redis_keys import command_label, key_prefix_enabled, safe_key_prefix

_F = "[Filtered]"
_PIPELINE = "redis.pipeline.execute"
_KEY_FIELDS = ("redis.key", "db.redis.key")
_TEXT_FIELDS = ("db.query.text",)
# Sentry copies the first argument as given here: ``SET usersmith v`` for a combined string.
_COMMAND_FIELDS = ("redis.command", "db.operation")


def _key(value: Any, command: str) -> Any:
    if isinstance(value, (list, tuple)):
        return [_key(v, command) for v in value]
    if key_prefix_enabled():
        prefix = safe_key_prefix(command, value)
        if prefix:
            return f"{prefix}:{_F}"
    return _F


def _command_text(value: Any) -> Any:
    """``SET 'session:abc' [Filtered]`` -> ``SET [Filtered]`` (or ``SET session:[Filtered]``)."""
    if not isinstance(value, str):
        return _F
    if value == _PIPELINE:
        return value
    command, _, rest = value.partition(" ")
    label = command_label(command)
    if label == "_OTHER":
        return _F
    if not rest:
        return label
    # Sentry quotes a key it took from the arguments. An unquoted word belongs to a
    # combined command string ("SET session:abc" + a value), which gives no prefix.
    quoted = rest[:1] in ("'", '"')
    arg = rest.lstrip("'\"")
    prefix = safe_key_prefix(label, arg) if quoted and key_prefix_enabled() else None
    return f"{label} {prefix}:{_F}" if prefix else f"{label} {_F}"


def _command_of(text: Any) -> str:
    return text.partition(" ")[0] if isinstance(text, str) and text else "GET"


def _scrub_mapping(m: Dict[str, Any], command: str) -> None:
    for name in _KEY_FIELDS:
        if name in m:
            m[name] = _key(m[name], command)
    for name in _TEXT_FIELDS:
        if name in m:
            m[name] = _command_text(m[name])
    for name in _COMMAND_FIELDS:
        if name in m:
            m[name] = command_label(m[name]) if isinstance(m[name], str) else _F
    if "cache.key" in m:
        m["cache.key"] = _key(m["cache.key"], command)
    if "redis.commands" in m:
        cmds = m["redis.commands"]
        if isinstance(cmds, dict) and isinstance(cmds.get("first_ten"), list):
            cmds["first_ten"] = [_command_text(c) for c in cmds["first_ten"]]
        elif isinstance(cmds, dict):
            cmds.pop("first_ten", None)
        else:
            m["redis.commands"] = _F


def _scrub_item(item: Any, *, crumb: bool) -> None:
    if not isinstance(item, dict):
        return
    kind = item.get("category") if crumb else item.get("op")
    if not isinstance(kind, str):
        return
    is_cache = not crumb and kind.startswith("cache.")
    if not (kind == ("redis" if crumb else "db.redis") or is_cache):
        return
    field = "message" if crumb else "description"
    command = _command_of(item.get(field))
    for name in ("data", "tags"):
        raw = item[name].get("redis.command") if isinstance(item.get(name), dict) else None
        if isinstance(raw, str):
            command = raw  # as given: a combined "SET k" string gives no prefix
            break
    if field in item:
        item[field] = _F if is_cache else _command_text(item[field])
    for name in ("data", "tags"):
        if name not in item:
            continue
        if isinstance(item[name], dict):
            _scrub_mapping(item[name], command)
        elif item[name] is not None:
            item[name] = {}


def _items(container: Any) -> Iterable[Any]:
    if isinstance(container, dict):
        container = container.get("values")
    return container if isinstance(container, list) else ()


def scrub_redis_data(event: Dict[str, Any]) -> None:
    """Drop key names from Redis breadcrumbs and spans, in place. Never raises.

    Spans include ``contexts.trace``: a Redis call that raised leaves its span current, so
    the error event carries it there.
    """
    contexts = event.get("contexts")
    trace = contexts.get("trace") if isinstance(contexts, dict) else None
    groups: List[Any] = [
        (_items(event.get("breadcrumbs")), True),
        (_items(event.get("spans")), False),
        ([trace] if isinstance(trace, dict) else [], False),
    ]
    for items, crumb in groups:
        for item in items:
            try:
                _scrub_item(item, crumb=crumb)
            except Exception:  # noqa: BLE001
                try:
                    item["message" if crumb else "description"] = _F
                    item["data"] = {}
                    item["tags"] = {}
                except Exception:  # noqa: BLE001
                    pass
