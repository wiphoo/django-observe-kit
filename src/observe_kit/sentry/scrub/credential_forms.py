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
# A quote mark, possibly backslash-escaped (JSON inside JSON). The run is bounded: an
# unbounded one is retried at every position of a long run of backslashes.
_QUOTE = r"""\\{0,4}["']"""
# A listed name, the punctuation that makes it an assignment, and the blanks after it.
# Blanks are spaces and tabs only, so a value is never read from the next line. The name
# must not follow a word character, ``.`` or ``-``: ``user_password`` is another name.
_NAME_RE = re.compile(
    rf"""(?<![\w.-])(?:"""
    # "name": v   'name' => v   \"name\"= v
    rf"""(?P<quote>{_QUOTE})(?P<quoted>{_NAMES})(?P=quote)[ \t]*(?:=>|[:=](?!=))"""
    # name: v   name => v   name = v   name= v   (never ``name == v``)
    rf"""|(?P<plain>{_NAMES})(?:[ \t]*(?::|=>)|[ \t]+=(?!=)|[ \t]*=[ \t]+(?!=))"""
    # --name=v   --name = v   --name => v   --name v
    rf"""|-{{1,2}}(?P<flag>{_NAMES})(?:[ \t]*(?:=>|=(?!=))|[ \t]+)"""
    # x-api-key=v, but not as a URL query pair
    rf"""|(?<![?&])(?P<header>{_HEADER_NAMES})=(?!=)"""
    rf""")[ \t]*""",
    re.IGNORECASE,
)
# A bare value ends at a blank, a quote, ``<`` or ``>``, or at a backslash that is
# followed by a quote.
_BARE_CHAR = r"""(?:[^\s"'<>\\]|\\(?!["']))"""
_VALUE_RE = re.compile(
    # inside backslash-escaped quotes: up to the next quote or backslash
    rf"""(?P<escaped>\\{{1,4}}["'])(?P<escaped_value>[^"'\\\n]*)"""
    # quoted: up to the closing quote, honouring escapes; an unclosed one ends the line
    rf"""|(?P<q>["'])(?P<quoted_value>(?:(?!(?P=q))[^\\\n]|\\.)*)(?P=q)?"""
    rf"""|(?P<bare>{_BARE_CHAR}+)""",
    re.IGNORECASE,
)
# A value may sit inside a few opening brackets: ``(abc)``, ``["abc"]``.
_OPENERS_RE = re.compile(r"""[\[({]{0,8}""")
# The authorization header names: a scheme word may come before the credentials.
_AUTHORIZATION = frozenset({"authorization", "proxy-authorization", "x-authorization"})
_SCHEME_RE = re.compile(r"""(?:bearer|basic|negotiate|token|apikey)[ \t]+""", re.IGNORECASE)
_DIGEST_RE = re.compile(r"""digest[ \t]+""", re.IGNORECASE)
_DIGEST_PARAM_RE = re.compile(
    r"""(?P<key>[a-z]+)[ \t]*=[ \t]*(?:"(?P<quoted>[^"\n]*)"|(?P<bare>[^\s,"]+))[ \t]*,?[ \t]*""",
    re.IGNORECASE,
)
_DIGEST_SECRETS = frozenset({"username", "response", "cnonce"})
_COOKIE_RE = re.compile(r"""[^\n]+""")


def _is_placeholder(word: str) -> bool:
    # ``{token}`` is a format placeholder; an opening brace that is never closed is not.
    return bool(NOT_A_SECRET_RE.fullmatch(word)) and not (
        word.startswith("{") and not word.endswith("}")
    )


def _bare_span(text: str, pos: int) -> tuple[int, int]:
    """The span of the value that starts at ``pos`` (empty when there is none)."""
    opened = _OPENERS_RE.match(text, pos)
    start = opened.end() if opened else pos
    match = _VALUE_RE.match(text, start)
    if match is None:
        return pos, pos
    if match["escaped"]:
        return match.span("escaped_value")
    if match["q"]:
        return match.span("quoted_value")
    begin, end = match.span("bare")
    word = text[pos:end]
    stripped = word.rstrip(TRAILING)
    # A placeholder, whole or without the punctuation after it.
    if _is_placeholder(word) or _is_placeholder(stripped):
        return end, end
    return begin, begin + len(text[begin:end].rstrip(TRAILING))


def _value_spans(text: str, pos: int, name: str) -> list[tuple[int, int]]:
    """Where the values that follow the name at ``pos`` are."""
    if name in _COOKIES and not text.startswith(('"', "'", "\\"), pos):
        # A cookie value holds ``;`` and ``=``: it runs to the end of the line.
        cookie = _COOKIE_RE.match(text, pos)
        return [cookie.span()] if cookie else []
    if name in _AUTHORIZATION:
        digest = _DIGEST_RE.match(text, pos)
        if digest:
            spans: list[tuple[int, int]] = []
            cursor = digest.end()
            while (param := _DIGEST_PARAM_RE.match(text, cursor)) is not None:
                if param["key"].lower() in _DIGEST_SECRETS:
                    spans.append(param.span("quoted" if param["quoted"] is not None else "bare"))
                cursor = param.end()
            if spans:
                return spans
        scheme = _SCHEME_RE.match(text, pos)
        if scheme and _bare_span(text, scheme.end()) != (scheme.end(), scheme.end()):
            pos = scheme.end()
    return [_bare_span(text, pos)]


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
        scanned = match.end()
        for start, end in _value_spans(text, match.end(), name):
            scanned = max(scanned, end)
            value = text[start:end]
            if value.strip() and not NOT_A_SECRET_RE.fullmatch(value):
                parts += (text[copied:start], QUERY_REDACTED)
                copied = end
    if not parts:
        return text
    parts.append(text[copied:])
    return "".join(parts)
