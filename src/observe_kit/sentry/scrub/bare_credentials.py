"""``name=value`` credentials in free text with no URL or path before them."""

from __future__ import annotations

import re

from ...conf import BODY_SECRET_KEYS, QUERY_REDACTED
from .credential_forms import NOT_A_SECRET_RE as _NOT_A_SECRET_RE
from .credential_forms import TRAILING as _TRAILING
from .credential_forms import redact_credential_forms

# Only the names that are unambiguous outside a URL query: ``code=404`` or ``key=...``
# in prose is usually ordinary data. The name must start the text or follow one of
# these separators, so ``user_password=`` and ``csrf_token=`` are not matched.
_SEPARATORS = r"""\s(\[{"',;:?&)\]}|"""
_NAMES = "|".join(map(re.escape, sorted(BODY_SECRET_KEYS, key=len, reverse=True)))
# Where the next credential starts. An unquoted value stops there: reading on would
# hide it, and its own value may be quoted or be one the URL scrubbing does not own.
_NEXT = rf"""[{_SEPARATORS}](?:{_NAMES})="""
# A quoted value stops only where the next one opens a quote: reading past an unclosed
# quote would leave that value behind. The text can also end right after the ``=``,
# because the URL scrubbing passes fragments cut at a quote.
_QUOTED_NEXT = rf"""{_NEXT}(?=["']|\Z)"""
_ASSIGNMENT_RE = re.compile(
    rf"""(?<![^{_SEPARATORS}])(?:{_NAMES})=(?:"""
    rf""""(?P<double>(?:(?!{_QUOTED_NEXT})[^"\n])+)\""""
    rf"""|'(?P<single>(?:(?!{_QUOTED_NEXT})[^'\n])+)'"""
    # An unquoted value, or one whose quote is never closed. A quote followed by
    # punctuation is code, such as ``split("token=")[1]``.
    rf"""|(?:["'](?![)\]}},;:]))?(?!=)(?P<bare>(?:(?!{_NEXT})[^\s&"'<>])+))""",
    re.IGNORECASE,
)
# The last character that ends a URL: whitespace, or one a URL does not hold unencoded.
_LAST_URL_END_RE = re.compile(r"""[\s"'<>](?=[^\s"'<>]*\Z)""")
# A ``?`` that follows something: the word is a URL or a path with a query. A ``#``
# is not one: operator rules never apply to fragments, so nothing there is left alone.
_URL_MARK_RE = re.compile(r"""(?<=[^\s(\[{"'])\?""")


def redact_bare_credentials(text: str) -> str:
    """Redact the values of listed credential names written outside any URL.

    The forms are ``name=value`` and, through :func:`redact_credential_forms`,
    ``name: value``, ``"name": "value"``, ``--name value`` and the like. A
    ``?name=`` or ``&name=`` pair of a URL or path query is left to the URL
    scrubbing, where operator mask and hash rules apply. Returns ``text`` itself
    when nothing is redacted.
    """
    redacted = _redact_assignments(text) if "=" in text else text
    return redact_credential_forms(text if redacted == text else redacted)


def _redact_assignments(text: str) -> str:
    # How far the text has been searched for URL context, and what was found.
    scanned = 0
    in_url = False

    def redact(match: re.Match[str]) -> str:
        nonlocal scanned, in_url
        # Each stretch of text is looked at once, so many matches stay linear.
        end = _LAST_URL_END_RE.search(text, scanned, match.start())
        if end:
            scanned, in_url = end.end(), False
        in_url = in_url or _URL_MARK_RE.search(text, scanned, match.start()) is not None
        scanned = match.start()
        # The URL scrubbing splits a query at ``&`` only and ends it at a quote, so no
        # other pair, and no quoted value, is its own.
        quoted = text.startswith(('"', "'"), match.start() + match[0].index("=") + 1)
        if in_url and not quoted and text[match.start() - 1] in "?&":
            return match[0]
        # Handled here: a ``?`` inside this value must not count as a URL's, nor one
        # right after it, which only joins it to what follows.
        scanned = match.end() + text.startswith("?", match.end())
        if '"' in match[0] or "'" in match[0]:
            in_url = False
        group = match.lastgroup
        assert group is not None  # every alternative of the value is a named group
        value = match[group]
        secret = value.rstrip(_TRAILING) if group == "bare" else value
        if not secret or _NOT_A_SECRET_RE.fullmatch(secret):
            return match[0]
        begin = match.start(group) - match.start()
        return match[0][:begin] + QUERY_REDACTED + match[0][begin + len(secret) :]

    return _ASSIGNMENT_RE.sub(redact, text)
