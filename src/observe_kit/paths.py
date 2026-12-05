"""Request-path exclusion shared by the logging, tracing and metrics middleware.

A plain entry is an exact match on ``request.path`` and must start with ``/``. An entry
prefixed ``re:`` is a regex applied with :func:`re.fullmatch`, so a pattern can never hide
more than it spells out. ``request.path`` is percent-decoded (``/a%3Fb`` arrives as
``/a?b``, ``/a%20b`` as ``/a b``), so exact entries match the decoded form and may contain
``?``, ``#`` or spaces.

A path longer than :data:`MAX_REGEX_PATH_LENGTH` characters is never tried against a regex
entry (exact entries still apply), so it is observed even if a regex would exclude it. This
only limits the cost of low-degree polynomial patterns; it does not protect against
high-degree (``.*.*.*.*x``) or exponential patterns, and there is no timeout. Each request
calls :meth:`PathMatcher.matches` several times (once per middleware), so a slow pattern's
cost multiplies.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Final, Iterable, List, Literal, Tuple

from django.core.exceptions import ImproperlyConfigured

if TYPE_CHECKING:
    from .settings import ObserveKitSettings

RE_PREFIX: Final = "re:"
# Paths longer than this (decoded characters) are not tested against ``re:`` entries, so a
# regex never excludes them (fail open: they are observed). This only caps LOW-degree
# polynomial cost: ``.*.*.*x`` is fast at 512 characters but ``.*.*.*.*x`` takes seconds and
# ``.*.*.*.*.*x`` does not finish, and exponential patterns such as ``(/?a+)+z`` stall on
# about 26 characters. There is no timeout. Prefer exact entries or simple anchored patterns.
MAX_REGEX_PATH_LENGTH: Final = 512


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
        return path in self._exact or (
            len(path) <= MAX_REGEX_PATH_LENGTH and any(rx.fullmatch(path) for rx in self._regexes)
        )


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
