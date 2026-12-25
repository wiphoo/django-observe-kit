"""Credential values written as ``name: value``, ``"name": "value"``, ``--name value``, ..."""

from __future__ import annotations

import re
from collections.abc import Set as AbstractSet

from ...conf import BODY_SECRET_KEYS, DROP_HEADERS, QUERY_REDACTED

# Values that hide nothing: empty-ish, format placeholders and redaction markers.
NOT_A_SECRET_RE = re.compile(
    r"None|null|\?|\*+|%(?:\([^)]*\))?[a-z]|\{\w*\}?|\[Filtered\]?|" + QUERY_REDACTED
)
# Sentence punctuation after a value, not part of it.
TRAILING = ",;:.)]}"

_COOKIES = frozenset({"cookie", "set-cookie"})


def _alternation(names: AbstractSet[str]) -> str:
    return "|".join(map(re.escape, sorted(names, key=len, reverse=True)))


_NAMES = _alternation(BODY_SECRET_KEYS | DROP_HEADERS)
# Header names the ``name=value`` pass does not own.
_HEADER_NAMES = _alternation(DROP_HEADERS - BODY_SECRET_KEYS)
_ANY_NAME_RE = re.compile(_NAMES, re.IGNORECASE)
# A quote mark, possibly backslash-escaped (JSON inside JSON).
_QUOTE = r"""\\*["']"""
# A listed name, the punctuation that makes it an assignment, and the blanks after it.
# Blanks are spaces and tabs only, so a value is never read from the next line. The name
# must not follow a word character, ``.`` or ``-``: ``user_password`` is another name.
_NAME_RE = re.compile(
    rf"""(?<![\w.-])(?:"""
    # "name": v   'name' => v   \"name\"= v
    rf"""(?P<quote>{_QUOTE})(?P<quoted>{_NAMES})(?P=quote)[ \t]*(?:=>|[:=](?!=))"""
    # name: v   name => v   name = v   name= v   (never ``name == v``)
    rf"""|(?P<plain>{_NAMES})(?:[ \t]*(?::|=>)|[ \t]+=(?!=)|[ \t]*=[ \t]+(?!=))"""
    # --name=v   --name v
    rf"""|-{{1,2}}(?P<flag>{_NAMES})(?:=|[ \t]+)"""
    # x-api-key=v, but not as a URL query pair
    rf"""|(?<![?&])(?P<header>{_HEADER_NAMES})=(?!=)"""
    rf""")[ \t]*""",
    re.IGNORECASE,
)
_STOP = r"""\s"'<>\\"""
_VALUE_RE = re.compile(
    # inside backslash-escaped quotes: up to the next quote or backslash
    rf"""(?P<escaped>\\+["'])(?P<escaped_value>[^"'\\\n]*)"""
    # quoted: up to the closing quote, honouring escapes; an unclosed one ends the line
    rf"""|(?P<q>["'])(?P<quoted_value>(?:(?!(?P=q))[^\\\n]|\\.)*)(?P=q)?"""
    # unquoted, after an optional authorization scheme word; a container is skipped
    rf"""|(?:(?:bearer|basic|digest|negotiate|token|apikey)[ \t]+)?"""
    rf"""(?P<bare>[^{_STOP}{{\[(][^{_STOP}]*)""",
    re.IGNORECASE,
)
_COOKIE_RE = re.compile(r"""[^\n"'\\]+""")


def _value_span(text: str, pos: int, name: str) -> tuple[int, int] | None:
    """Where the value that starts at ``pos`` is, or None when there is none."""
    if name in _COOKIES and not text.startswith(('"', "'", "\\"), pos):
        # A cookie value holds ``;`` and ``=``: it runs to the end of the line.
        cookie = _COOKIE_RE.match(text, pos)
        return cookie.span() if cookie else None
    match = _VALUE_RE.match(text, pos)
    if match is None:
        return None
    if match["escaped"]:
        return match.span("escaped_value")
    if match["q"]:
        return match.span("quoted_value")
    start, end = match.span("bare")
    return start, start + len(text[start:end].rstrip(TRAILING))


def redact_credential_forms(text: str) -> str:
    """Redact the value after a listed credential name written as ``name: value``.

    The forms are ``name: v``, ``name => v``, ``name = v``, a quoted name
    (``"name": "v"``), ``--name=v`` and ``--name v``, ``Authorization: Bearer v``
    and, for header names, ``x-api-key=v``. Only the value is replaced. Returns
    ``text`` itself when nothing is redacted.
    """
    if _ANY_NAME_RE.search(text) is None:
        return text
    parts: list[str] = []
    copied = scanned = 0
    while (match := _NAME_RE.search(text, scanned)) is not None:
        name = (match["quoted"] or match["plain"] or match["flag"] or match["header"]).lower()
        span = _value_span(text, match.end(), name)
        if span is None:
            scanned = match.end()
            continue
        start, end = span
        value = text[start:end]
        scanned = max(end, match.end())
        if not value.strip() or NOT_A_SECRET_RE.fullmatch(value):
            continue
        parts += (text[copied:start], QUERY_REDACTED)
        copied = scanned = end
    if not parts:
        return text
    parts.append(text[copied:])
    return "".join(parts)
