"""Combine two scrubbed forms of one text: show only what both of them show."""

from __future__ import annotations

import re
from typing import Set

from ...conf import BODY_REDACTED, QUERY_REDACTED
from .decode import bounded_unquote

# A percent escape (nested ``%2540`` ones too) or, as group 1, a word. Escapes are
# matched so their hex digits don't stick to the word after them. A word ends where
# ASCII meets non-ASCII, so it splits the same whether the non-ASCII part is encoded.
_WORD_RE = re.compile(r"%(?:25)*[0-9A-Fa-f]{2}|([A-Za-z0-9]+|[^\W_A-Za-z0-9]+)")
_DIGEST_RE = re.compile(r"[0-9a-f]{64}")  # a ``sha256`` hex digest
_MARKERS = {QUERY_REDACTED.casefold(), BODY_REDACTED.strip("[]").casefold()}


def _words(text: str) -> Set[str]:
    """The words of ``text``, as written and percent-decoded, casefolded."""
    return {
        match[1].casefold()
        for form in (text, bounded_unquote(text)[0])
        for match in _WORD_RE.finditer(form)
        if match[1]
    }


def withhold(text: str, output: str, other: str) -> str:
    """``output``, keeping only the words that ``other`` shows too.

    ``output`` and ``other`` are two scrubbed forms of ``text``. The result is
    ``output`` with words replaced, so it never shows more than ``output`` does.
    Also kept: words the scrubbing made itself, which are not in ``text`` and are a
    hash or no longer than what a mask keeps. Any other new word is replaced: the
    URL passes can glue two words into one when they drop a delimiter. Linear.
    """
    if output == other:
        return output
    shown = _words(other) | _MARKERS
    original = _words(text)

    def keep_or_replace(match: re.Match[str]) -> str:
        if not match[1]:
            return match[0]
        word = match[1].casefold()
        made = word not in original and (len(word) <= 2 or _DIGEST_RE.fullmatch(word))
        return match[0] if word in shown or made else QUERY_REDACTED

    return _WORD_RE.sub(keep_or_replace, output)
