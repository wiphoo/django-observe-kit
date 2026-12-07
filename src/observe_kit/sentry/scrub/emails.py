"""Email masking backstop for the Sentry PII scrubber.

Emails are the one unambiguous PII pattern masked wherever they appear — under
any key, in free text, in a query value, or hidden behind percent-encoding
(``alice%40example.com`` and nested ``%2540`` forms). This seam owns that
masking: :func:`_mask_emails` for a single value, :func:`_mask_emails_in_leaves`
for every string leaf/key of a container. All percent-decoding goes through the
single :mod:`.decode` seam.
"""

from __future__ import annotations

import re
from typing import Any, Dict, Mapping
from urllib.parse import unquote

from ...pii_rules import (
    _mask_value,
    contains_email,
    contains_encoded_email,
    replace_email_spans,
    replace_encoded_email_spans,
)
from .constants import REDACTED as _REDACTED
from .constants import WS_SPLIT_RE as _WS_SPLIT_RE
from .decode import MAX_DECODE_PASSES as _MAX_NESTED_URL_DECODE_PASSES
from .decode import decode_or_none as _decode_or_none
from .decode import decode_until as _decode_until
from .decode import still_encoded as _still_encoded

_UNMASKED_AT_RE = re.compile(r"(?<!\*\*\*)(?<!\[Filtered\])@")
# A run of name characters (a literal backslash escape counts as one) and an optional
# partial escape before a mask. Optional, so each run is consumed once: linear.
_REMAINDER_RE = re.compile(
    r"((?:[\w.%!$'^`{|}~+\-]+|\\(?:x[0-9A-Fa-f]{2}|u[0-9A-Fa-f]{4}|U[0-9A-Fa-f]{8}))*)"
    r"(\\[xuU](?=\*\*\*@))?"
)


def _trim_match(match: re.Match[str]) -> str:
    run = match.group(1)
    # No partial escape, or a run right after a backslash (a path component): keep.
    if match.group(2) is None or match.string.endswith("\\", 0, match.start()):
        return match.group(0)
    if match.string.endswith("@", 0, match.start()):  # the run is a domain: keep it
        return run
    return "" if run.startswith("\\") else run[:1]


def trim_masked_names(text: str) -> str:
    """Tidy the name part of masked addresses in more text encodings.

    An output step: it runs after all masking and only ever removes characters.
    """
    if "***@" not in text or "\\" not in text:
        return text
    return _REMAINDER_RE.sub(_trim_match, text)


def trim_masked_names_in_place(obj: Any) -> None:
    """:func:`trim_masked_names` on every string value of nested dicts and lists."""
    stack, seen = [obj], set()
    while stack:
        node = stack.pop()
        if id(node) in seen or not isinstance(node, (dict, list)):
            continue
        seen.add(id(node))
        for key, value in node.items() if isinstance(node, dict) else enumerate(node):
            if not isinstance(value, str):
                stack.append(value)
            elif (trimmed := trim_masked_names(value)) != value:
                node[key] = trimmed


def _mask_emails(value: Any, redact_on_exhaust: bool = True) -> Any:
    """Mask unambiguous email tokens embedded in a value, regardless of key.

    The key-based rules only mask values whose *key* is in ``MASK_FIELDS``, so an
    email under a non-sensitive key (``q=alice@example.com``, a path segment, a
    tag/extra value, …) would pass through. Emails are the one unambiguous PII
    pattern the free-text scrubber already masks, so apply the same masking here
    for consistency. A percent-encoded email (``alice%40example.com``) that never
    passed through a URL/query parser is decoded and masked too. Applied to every
    string leaf of the event by :func:`_scrub_value_fields`, so the ``@`` / ``%40``
    fast-path keeps the common no-email case cheap.

    ``redact_on_exhaust`` controls the deeply-encoded failure mode: when the
    decode cap is exhausted (or an encoded email the bounded loop couldn't reach
    is suspected) the default is to redact wholesale, but a caller that must keep
    the rest of the value (:func:`_scrub_url` masking a path) passes ``False`` to
    instead mask the email spans in the still-encoded value via
    :func:`_mask_emails_basic`, redacting only when even that finds nothing.
    """
    if not isinstance(value, str):
        return value
    # Accumulate masking across *every* supported encoding depth rather than
    # returning after the first hit — a single leaf can carry emails at different
    # depths (``alice%40example.com bob%2540example.com``), and the event walk
    # invokes this helper only once, so a shallow match must not shadow a deeper
    # one. Each pass masks literal (``@``) and singly-encoded (``%40``) emails in
    # the current form, then decodes one level to expose the next depth.
    encoded = value
    masked = False
    cap_exhausted = False
    if "@" in encoded:
        encoded, count = replace_email_spans(encoded, _mask_value)
        masked = masked or bool(count)
    for _ in range(_MAX_NESTED_URL_DECODE_PASSES):
        if "%40" in encoded.lower():  # percent-encoded ``@``
            encoded, count = replace_encoded_email_spans(encoded, lambda s: _mask_value(unquote(s)))
            masked = masked or bool(count)
        if "%" not in encoded:
            break
        # Decode only email-carrying substrings within each whitespace token,
        # preserving the original separators so newlines/tabs aren't collapsed.
        # A token is decoded only when doing so exposes a new maskable email
        # pattern (an email or encoded-email match, or a ``%40``
        # that was previously invisible) — a punctuation-adjacent encoded
        # fragment like ``alice@example.com,progress=100%25`` is not decoded
        # into ``a***@example.com,progress=100%`` because the email pattern
        # was already matchable in the original token.
        parts = _WS_SPLIT_RE.split(encoded)
        changed = False
        for i, token in enumerate(parts):
            if i % 2 == 1:  # whitespace segment
                continue
            if "%" not in token:
                continue
            decoded_token = unquote(token)
            if decoded_token == token:
                continue
            # Accept when the decoded token exposes a new email pattern.
            # Check both one-level and two-level decodes so that a double-
            # encoded domain dot (``example%252Ecom`` → ``example%2Ecom``
            # → ``example.com``) is caught.
            double_decoded = (
                unquote(decoded_token)
                if decoded_token != token and "%" in decoded_token
                else decoded_token
            )
            has_new_email = (
                (contains_email(decoded_token) and not contains_email(token))
                or (contains_encoded_email(decoded_token) and not contains_encoded_email(token))
                or (contains_email(double_decoded) and not contains_email(token))
                or (contains_encoded_email(double_decoded) and not contains_encoded_email(token))
                or ("%40" in decoded_token.lower() and "%40" not in token.lower())
            )
            if has_new_email:
                # Decode and mask email substrings without corrupting unrelated
                # percent-encoded data. When the regex matches the original token
                # directly, substitute only the email span. When the email is too
                # deeply encoded for the regex to see through (e.g.
                # ``alice%2540example.com`` — ``%40`` is two layers deep), decode
                # the full token to expose it; the side effect of decoding
                # adjacent encoded data (``progress=100%25`` → ``progress=100%``)
                # is acceptable compared to leaking the email.
                def _decode_mask(matched: str) -> str:
                    return _mask_value(unquote(matched))

                if contains_encoded_email(token):
                    parts[i] = replace_encoded_email_spans(token, _decode_mask)[0]
                else:
                    # Decode one level at a time until an encoded email surfaces
                    # (else to the cap) and mask the emails that exposes. Shares
                    # the single bounded-decode seam.
                    decoded, matched = _decode_until(token, contains_encoded_email)
                    if matched:
                        decoded = replace_encoded_email_spans(decoded, _decode_mask)[0]
                    decoded = replace_email_spans(decoded, _mask_value)[0]
                    # Never emit a decoded token this backstop did not scrub: a
                    # decoded ``@`` that is not a masked email is some other
                    # hidden structure (a nested ``scheme://user:pass@host``
                    # credential) that only the encoding was hiding. Keep the
                    # ORIGINAL token; the still-encoded check below redacts it.
                    if len(_UNMASKED_AT_RE.findall(decoded)) > len(_UNMASKED_AT_RE.findall(token)):
                        continue
                    parts[i] = decoded
                masked = True
                changed = True
        if not changed:
            break
        encoded = "".join(parts)
        if "@" in encoded:  # a decode pass exposed a shallower-encoded email
            encoded, count = replace_email_spans(encoded, _mask_value)
            masked = masked or bool(count)
    else:
        # Loop exhausted all iterations — the decode cap was reached while the
        # value was still changing. Redact regardless of ``masked`` so a deeply
        # encoded email behind a shallower one doesn't slip through.
        cap_exhausted = True
    if cap_exhausted:
        if not redact_on_exhaust:
            return _mask_emails_basic(value)
        return _REDACTED
    if _still_encoded(encoded):
        # Still percent-encoded after the passes above. Bounded-decode to see
        # whether the encoding actually hides an email before destroying context.
        # A lone ``%25`` — a benign *doubly-encoded percent* like
        # ``progress=100%2525`` or ``abc%2525def`` — is NOT evidence on its own:
        # one decode leaves ``%25`` and the old heuristic redacted on that alone,
        # wiping harmless captured data. Redact only once decoding reveals an
        # email indicator — a literal ``@`` (not the ``[Filtered]@`` masking
        # marker) or a matching address; ``%40`` is covered because full decoding
        # turns it into ``@`` — or the decode cap is hit while still changing (a
        # deeper email the bounded passes couldn't reach).
        fully_decoded = _decode_or_none(encoded)
        if fully_decoded is None:
            return _REDACTED if redact_on_exhaust else _mask_emails_basic(value)
        # Runs even when another address was already masked, so a second deeper
        # encoded address can't hide behind it. The mask marker ``x***@dom`` is
        # excluded by the lookbehind so masked values with benign ``%25`` stay.
        if _UNMASKED_AT_RE.search(fully_decoded) or (
            contains_email(fully_decoded) or contains_encoded_email(fully_decoded)
        ):
            return _REDACTED if redact_on_exhaust else _mask_emails_basic(value)
        return encoded
    return encoded if masked else value


def _mask_emails_basic(value: str) -> Any:
    """Mask emails in an encoded value with the unbounded basic regexes.

    The fallback :func:`_mask_emails` uses when it gives up on a deeply encoded
    value (decode cap exhausted, or an encoded email the bounded loop couldn't
    reach): mask the email spans in the still-encoded ``value`` directly so the
    rest is preserved — a path's unrelated ``%2F`` / ``%20`` escapes stay intact
    — and only redact wholesale when even that finds no email (a fully
    recoverable encoded address). The regexes see only one or two encoding layers,
    so the masked result is also redacted when it is still encoded past the
    decode cap, or when its fully decoded form still holds an email address. A
    masked span (``a***@example.com``) is not an address, so it does not count.
    """
    masked = replace_encoded_email_spans(value, lambda s: _mask_value(unquote(s)))[0]
    masked = replace_email_spans(masked, _mask_value)[0]
    if masked == value:
        return _REDACTED
    decoded = _decode_or_none(masked)
    if decoded is None or contains_email(decoded) or contains_encoded_email(decoded):
        return _REDACTED
    return masked


def _mask_email_key(key: Any) -> Any:
    """Mask emails in string keys while preserving malformed non-string keys."""
    return _mask_emails(key)


def _dedupe_masked_key(mapping: Mapping[Any, Any], key: Any, taken: Dict[str, int]) -> Any:
    """Return a non-conflicting key after masking may collapse distinct keys.

    ``taken`` is one dict per rebuilt ``mapping`` (keys are only ever added to it):
    for each key, the highest suffix known to be in use, so probing resumes there
    instead of restarting at ``#2``, which was quadratic when many keys collapsed.
    """
    if key not in mapping:
        return key
    if not isinstance(key, str):
        return key
    i = taken.get(key, 1) + 1
    while f"{key}#{i}" in mapping:
        i += 1
    taken[key] = i - 1  # ``#i`` itself is free until the caller stores it
    return f"{key}#{i}"


def _mask_emails_in_leaves(obj: Any) -> Any:
    """Mask emails in every string leaf *and* dict key of ``obj`` (no URL re-scrub), in place.

    Re-applies only the email backstop to request fields (``query_string`` /
    ``env`` / ``headers`` / a raw-body string) that were already fully
    URL/query-scrubbed by the request block and kept out of the whole-event walk
    — so their nested, already-hashed params aren't hashed a second time, while a
    plain email in an otherwise-unscrubbed value is still masked. Dict keys are
    also masked, matching the per-parameter key masking in :func:`_scrub_query_string`.

    Container types are covered consistently (dict/list mutated in place,
    tuple/set/frozenset rebuilt) so an email in a set-valued saved field is
    masked the same way the other recursive walkers handle it.
    """
    if isinstance(obj, str):
        return _mask_emails(obj)
    if isinstance(obj, dict):
        rebuilt: Dict[Any, Any] = {}
        suffixes: Dict[str, int] = {}
        for key, value in list(obj.items()):
            masked_key = _dedupe_masked_key(rebuilt, _mask_email_key(key), suffixes)
            rebuilt[masked_key] = _mask_emails_in_leaves(value)
        obj.clear()
        obj.update(rebuilt)
    elif isinstance(obj, (list, tuple)):
        rebuilt_list = [_mask_emails_in_leaves(item) for item in obj]
        if isinstance(obj, list):
            obj[:] = rebuilt_list
        else:
            obj = tuple(rebuilt_list)
    elif isinstance(obj, (set, frozenset)):
        obj = type(obj)(_mask_emails_in_leaves(item) for item in obj)
    return obj
