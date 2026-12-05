"""Request-path exclusion shared by the logging, tracing and metrics middleware.

A plain entry is an exact match on ``request.path`` and must start with ``/``. An entry
prefixed ``re:`` is a regex applied with :func:`re.fullmatch`, so a pattern can never hide
more than it spells out. Exact entries containing ``?`` or ``#`` or with leading/trailing
whitespace are rejected: they would silently never match. Inner spaces are allowed because
``request.path`` is percent-decoded (``/a%20b`` arrives as ``/a b``).
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Final, Iterable, List, Literal, Tuple

from django.core.exceptions import ImproperlyConfigured

if TYPE_CHECKING:
    from .settings import ObserveKitSettings

RE_PREFIX: Final = "re:"


class PathMatcher:
    """Compiled exclusion entries. Falsy when empty, so the default path costs one check."""

    __slots__ = ("_exact", "_regexes")

    def __init__(
        self, exact: frozenset[str] = frozenset(), regexes: Tuple["re.Pattern[str]", ...] = ()
    ) -> None:
        self._exact = exact
        self._regexes = regexes

    def __bool__(self) -> bool:
        return bool(self._exact or self._regexes)

    def matches(self, path: str) -> bool:
        return path in self._exact or any(rx.fullmatch(path) for rx in self._regexes)


def _entry_error(entry: object) -> str | None:
    """Return why ``entry`` is invalid, or None."""
    if not isinstance(entry, str):
        return "must be a string"
    if entry.startswith(RE_PREFIX):
        if not entry[len(RE_PREFIX) :]:
            return "regex after 're:' is empty"
        try:
            re.compile(entry[len(RE_PREFIX) :])
        except re.error as exc:
            return f"invalid regex ({exc})"
        return None
    if not entry.startswith("/"):
        return "must start with '/' (or use the 're:' prefix for a regex)"
    # request.path never carries the query or fragment, and a stray edge space is a typo.
    if "?" in entry or "#" in entry or entry != entry.strip():
        return "can never match request.path (no '?', '#' or leading/trailing whitespace)"
    return None


def validate_entries(entries: Iterable[object], *, setting: str) -> List[str]:
    """One human-readable error per invalid entry (empty list when all are valid)."""
    errors = []
    for entry in entries:
        reason = _entry_error(entry)
        if reason:
            errors.append(f"{setting}: entry {entry!r} {reason}.")
    return errors


def compile_matcher(entries: Iterable[object], *, setting: str) -> PathMatcher:
    """Compile ``entries``; raises :class:`ImproperlyConfigured` naming every bad entry."""
    entries = list(entries)
    errors = validate_entries(entries, setting=setting)
    if errors:
        raise ImproperlyConfigured(" ".join(errors))
    texts = [e for e in entries if isinstance(e, str)]
    return PathMatcher(
        frozenset(e for e in texts if not e.startswith(RE_PREFIX)),
        tuple(re.compile(e[len(RE_PREFIX) :]) for e in texts if e.startswith(RE_PREFIX)),
    )


def matcher_for_signal(
    cfg: "ObserveKitSettings", signal: Literal["logging", "tracing", "metrics"]
) -> PathMatcher:
    """Matcher for the shared list plus the signal's own list."""
    extra = getattr(cfg, f"exclude_paths_{signal}")
    return compile_matcher(
        (*cfg.exclude_paths, *extra), setting=f"EXCLUDE_PATHS/EXCLUDE_PATHS_{signal.upper()}"
    )
