"""``name=value`` credentials in free text with no URL or path before them."""

from __future__ import annotations

import re

from ...conf import BODY_SECRET_KEYS, QUERY_REDACTED

# Only the names that are unambiguous outside a URL query: ``code=404`` or ``key=...``
# in prose is usually ordinary data. The name must start the text or follow one of
# these separators, so ``client_secret=`` and ``csrf_token=`` are not matched.
_ASSIGNMENT_RE = re.compile(
    r"""(?<![^\s(\[{"',;:?&])"""
    rf"""(?:{"|".join(map(re.escape, sorted(BODY_SECRET_KEYS, key=len, reverse=True)))})="""
    r"""(?:"(?P<double>[^"\n]+)"|'(?P<single>[^'\n]+)'|(?P<bare>(?!=)[^\s&"'<>]+))""",
    re.IGNORECASE,
)
# Values that hide nothing: empty-ish, format placeholders and redaction markers.
_NOT_A_SECRET_RE = re.compile(
    r"None|null|\?|\*+|%(?:\([^)]*\))?[a-z]|\{\w*\}?|\[Filtered\]?|" + QUERY_REDACTED
)
# Sentence punctuation after a value, not part of it.
_TRAILING = ",;:.)]}"
_LAST_SPACE_RE = re.compile(r"\s(?=\S*\Z)")
# A ``?`` or ``#`` that follows something: the word is a URL or a path with a query.
_URL_MARK_RE = re.compile(r"""(?<=[^\s(\[{"'])[?#]""")


def redact_bare_credentials(text: str) -> str:
    """Redact the values of listed credential names written outside any URL.

    Queries of URLs and paths are left to the URL scrubbing, where operator mask and
    hash rules apply.
    """
    if "=" not in text:
        return text
    scanned = 0
    in_url = False

    def redact(match: re.Match[str]) -> str:
        nonlocal scanned, in_url
        # Each stretch of text is looked at once, so many matches stay linear.
        space = _LAST_SPACE_RE.search(text, scanned, match.start())
        if space:
            scanned, in_url = space.end(), False
        in_url = in_url or _URL_MARK_RE.search(text, scanned, match.start()) is not None
        scanned = match.start()
        group = match.lastgroup
        assert group is not None  # every alternative of the value is a named group
        value = match[group]
        secret = value.rstrip(_TRAILING) if group == "bare" else value
        if in_url or not secret or _NOT_A_SECRET_RE.fullmatch(secret):
            return match[0]
        begin = match.start(group) - match.start()
        return match[0][:begin] + QUERY_REDACTED + match[0][begin + len(secret) :]

    return _ASSIGNMENT_RE.sub(redact, text)
