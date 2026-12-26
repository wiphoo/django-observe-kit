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
    # inside backslash-escaped quotes: up to the same escaped quote (the same number of
    # backslashes and the same quote character), or the end of the line
    rf"""(?P<escaped>(?P<eb>\\{{1,4}})(?P<eq>["']))"""
    rf"""(?P<escaped_value>(?:(?!(?<!\\)(?P=eb)(?P=eq))[^\n])*)"""
    # quoted: up to the closing quote, honouring escapes; a quote directly followed by a
    # word character, or directly after a backslash pair, does not close it; an unclosed
    # one ends the line
    rf"""|(?P<q>["'])(?P<quoted_value>(?:(?!(?P=q))[^\\\n]|\\.|(?P=q)(?=\w)|(?<=\\)(?P=q))*)(?P=q)?"""
    rf"""|(?P<bare>{_BARE_CHAR}+)""",
    re.IGNORECASE,
)
# Up to this many ``(`` may open a value: ``(abc)``. More are read as the rest of the line.
_MAX_PARENS = 8
# A ``[`` or ``{`` value is read to its matching close, within these bounds; when it is
# unclosed or the bounds are hit, to the end of the line.
_MAX_DEPTH = 32
_MAX_CONTAINER = 4096
# A bracket, a quoted string (so a bracket inside it does not count), or other text.
_CONTAINER_TOKEN_RE = re.compile(
    r"""[\[\](){}]|"(?:[^"\\\n]|\\.)*"|'(?:[^'\\\n]|\\.)*'|[^\[\](){}"'\n]+"""
)
# The authorization header names: more scheme words, and Digest fields.
_AUTHORIZATION = frozenset({"authorization", "proxy-authorization", "x-authorization"})
_SCHEME_RE = re.compile(r"""(?:bearer|basic|negotiate)[ \t]+""", re.IGNORECASE)
_AUTHORIZATION_SCHEME_RE = re.compile(
    r"""(?:bearer|basic|negotiate|token|apikey|digest)[ \t]+""", re.IGNORECASE
)
_SCHEME_WORD_RE = re.compile(r"""[\w~+/.-]""")
_DIGEST_RE = re.compile(r"""digest[ \t]+""", re.IGNORECASE)
_DIGEST_PARAM_RE = re.compile(
    r"""(?P<key>[a-z]+\*?)[ \t]*=[ \t]*"""
    r"""(?:"(?P<quoted>(?:[^"\\\n]|\\.)*)"|(?P<bare>[^\s,"]+))[ \t]*,?[ \t]*""",
    re.IGNORECASE,
)
_DIGEST_SECRETS = frozenset({"username", "response", "cnonce"})
_COOKIE_RE = re.compile(r"""[^\n]+""")
_LIST_JOIN_RE = re.compile(r"""[,;][\[{]""")
_GLUED_RE = re.compile(r"""(?:[^\s"'<>,;]|[,;](?![\[{]))+""")


def _is_placeholder(word: str) -> bool:
    # ``{token}`` is a format placeholder; an opening brace that is never closed is not.
    return bool(NOT_A_SECRET_RE.fullmatch(word)) and not (
        word.startswith("{") and not word.endswith("}")
    )


def _line_end(text: str, pos: int) -> int:
    end = text.find("\n", pos)
    return len(text) if end < 0 else end


def _container_end(text: str, pos: int) -> int:
    """The end of the ``[`` or ``{`` value at ``pos``: its matching close, or the line end."""
    depth = 0
    limit = min(len(text), pos + _MAX_CONTAINER)
    cursor = pos
    while cursor < limit and (token := _CONTAINER_TOKEN_RE.match(text, cursor)) is not None:
        first = token[0][0]
        if first in "[{(":
            depth += 1
            if depth > _MAX_DEPTH:
                break
        elif first in "]})":
            depth -= 1
            if depth == 0:
                return token.end()
        cursor = token.end()
    return _line_end(text, pos)


def _bare_span(text: str, pos: int) -> tuple[int, int]:
    """The span of the value that starts at ``pos`` (empty when there is none)."""
    start = pos
    while start - pos < _MAX_PARENS and text.startswith("(", start):
        start += 1
    if text.startswith("(", start):
        return pos, _line_end(text, start)
    match = _VALUE_RE.match(text, start)
    if match is None:
        return pos, pos
    if match["escaped"]:
        return match.span("escaped_value")
    if match["q"]:
        return match.span("quoted_value")
    begin, end = match.span("bare")
    if text[begin] in "[{":
        close = _container_end(text, begin)
        # Text glued to the close belongs to the value, as it does for a bare value.
        glued = _GLUED_RE.match(text, close)
        return begin, close + len(glued[0].rstrip(TRAILING)) if glued else close
    # Like the text glued to a container, a bare word ends before a ``,`` or ``;`` and a bracket.
    cut = _LIST_JOIN_RE.search(text, begin, end)
    word = text[begin : cut.start() if cut else end]
    return begin, begin + len(word.rstrip(TRAILING))


def _value_spans(text: str, pos: int, name: str) -> list[tuple[int, int]]:
    """Where the values that follow the name at ``pos`` are."""
    if name in _COOKIES and not text.startswith(('"', "'", "\\"), pos):
        # A cookie value holds ``;`` and ``=``: it runs to the end of the line.
        cookie = _COOKIE_RE.match(text, pos)
        return [cookie.span()] if cookie else []
    authorization = name in _AUTHORIZATION
    if authorization and (digest := _DIGEST_RE.match(text, pos)) is not None:
        spans: list[tuple[int, int]] = []
        cursor = digest.end()
        fields = 0
        more = False
        while (param := _DIGEST_PARAM_RE.match(text, cursor)) is not None:
            fields += 1
            if param["key"].lower().rstrip("*") in _DIGEST_SECRETS:
                spans.append(param.span("quoted" if param["quoted"] is not None else "bare"))
            cursor = param.end()
            more = param[0].rstrip(" \t").endswith(",")
        if fields:
            if more:
                # A comma promises another parameter that did not parse: redact the rest.
                spans.append((cursor, _line_end(text, cursor)))
            return spans
    scheme = (_AUTHORIZATION_SCHEME_RE if authorization else _SCHEME_RE).match(text, pos)
    # The scheme word stays when something follows it.
    if scheme and _bare_span(text, scheme.end()) != (scheme.end(), scheme.end()):
        pos = scheme.end()
    elif authorization and _SCHEME_WORD_RE.match(text, pos):
        # A scheme word this module does not know (``DPoP``, ``OAuth``): nothing on the line
        # after the header name is kept, so its parameters cannot be left behind.
        first = _bare_span(text, pos)
        if (
            not _is_placeholder(text[slice(*first)])
            and text[first[1] : _line_end(text, pos)].strip()
        ):
            return [(pos, _line_end(text, pos))]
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
            if value.strip() and not _is_placeholder(value):
                parts += (text[copied:start], QUERY_REDACTED)
                copied = end
    if not parts:
        return text
    parts.append(text[copied:])
    return "".join(parts)
