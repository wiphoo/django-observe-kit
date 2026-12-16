"""Remove literal values from SQL text before it is recorded on a span."""

import re

_MAX_LENGTH = 2000
# Only this much of a statement is read, to bound the time spent on bulk inserts.
# A token cut short here is hidden to the end.
_MAX_INPUT = 20_000

# Order matters: identifiers, parameters and words are matched so that the digits and
# quotes inside them are not read as values. Where the end of a token depends on the
# server (a nested comment, or \' in a plain string) it runs to the end of the statement.
_TOKENS = re.compile(
    r"""
    (?P<ident>"(?:[^"]|"")*"(?!"))
    |(?P<unclosed>".*)
    |(?P<comment>--[^\n]*|/\*(?:(?!/\*).)*?\*/|/\*.*)
    |(?P<ambiguous>'(?:''|[^'])*?\\'.*)
    |(?P<string>[eE]'(?:\\.|''|[^'\\])*'?|'(?:''|[^'])*'?)
    |(?P<dollar>\$(?P<tag>(?:(?:[A-Za-z_]|[^\x00-\x7f])(?:[A-Za-z0-9_]|[^\x00-\x7f])*)?)\$
        .*?(?:\$(?P=tag)\$|\Z))
    |(?P<param>\$\d+|%\(\w*\)s|%s)
    |(?P<word>[A-Za-z_][\w$]*)
    |(?P<number>\.?\d[\w.]*)
    """,
    re.S | re.X,
)


def _replace(match: "re.Match[str]") -> str:
    kind = match.lastgroup
    if kind in ("unclosed", "ambiguous", "string", "dollar", "number"):
        return "?"
    if kind == "comment":
        return " "
    return match.group()


def scrub_sql(sql: str) -> str:
    """Return ``sql`` with literals as ``?`` and comments removed, at most 2000 characters."""
    scrubbed = _TOKENS.sub(_replace, sql[:_MAX_INPUT])
    if len(sql) > _MAX_INPUT or len(scrubbed) > _MAX_LENGTH:
        return scrubbed[: _MAX_LENGTH - 3] + "..."
    return scrubbed
