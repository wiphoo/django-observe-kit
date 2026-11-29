"""The bare-credential pass must not make the URL scrubbing show what it hid in 0.1.0."""

from __future__ import annotations

import hashlib
import logging
import random
import time
from collections.abc import Iterator
from dataclasses import replace
from urllib.parse import unquote

import pytest

from observe_kit.log_sanitize import sanitize_record
from observe_kit.otel.sanitize import scrub_span_text
from observe_kit.pii_rules import PiiConfig, PiiLevel, get_pii_config, set_pii_config
from observe_kit.sentry.config import _PiiOpts, _scrub_text, scrub_event
from observe_kit.sentry.scrub.merge import withhold

# ``(text, what 0.1.0 hid)``. With only the bare pass in front of the URL scrubbing,
# every listed value was shown: it rewrote the ``?``, ``#`` or ``//`` that told the
# URL passes to hide it.
HIDDEN_IN_0_1_0 = [
    ("msg: api_key=Zq1qZ#xtoken=Zq2qZ&x&key=Zq3qZ;", ["Zq2qZ", "Zq3qZ"]),
    ("ids[]=//h/Zq1qZ]token=Zq2qZ#x&session=Zq3qZ|x}", ["Zq3qZ"]),
    ('#email="Zq1qZ"?password=Zq2qZ%3Fx&session=[Zq3qZ] ', ["Zq3qZ"]),
    ("?next=Zq1qZ|x:token=Zq2qZ]x?key=Zq3qZ;x&email=Zq4qZ?x)", ["Zq3qZ", "Zq4qZ"]),
    ('password=http://h.test/p?z=Zq1qZ&email=Zq2qZ";code=Zq3qZ|x;', ["Zq2qZ"]),
    ('?token=http://h.test/p?z=Zq1qZ&code=a?Zq2qZ;phone="a?b Zq3qZ""', ["Zq2qZ"]),
]

# What only the bare pass hides, because the URL passes alone leave it readable.
CHAINED = [
    ('token="abc?def";password=hunter2', 'token="REDACTED";password=REDACTED'),
    ('token="abc?def"&password=hunter2', 'token="REDACTED"&password=REDACTED'),
    ("token=a?b;secret=s3 password=hunter2", "token=REDACTED;secret=REDACTED password=REDACTED"),
]


@pytest.fixture(autouse=True)
def _basic() -> Iterator[None]:
    original = get_pii_config()
    set_pii_config(PiiConfig(levels={"logs": "BASIC", "otel": "BASIC"}))
    yield
    set_pii_config(original)


def _log(text: str) -> str:
    record = logging.LogRecord("app", logging.INFO, "app.py", 1, text, None, None)
    return sanitize_record(record, lambda exc_info: "").getMessage()


def _sentry(text: str) -> str:
    return str(scrub_event({"message": text})["message"])


PATHS = [scrub_span_text, _sentry, _log]


@pytest.mark.parametrize("scrub", PATHS)
@pytest.mark.parametrize("text,hidden", HIDDEN_IN_0_1_0)
def test_what_the_url_passes_hid_stays_hidden(scrub, text: str, hidden: list[str]) -> None:
    out = scrub(text)

    assert [secret for secret in hidden if secret in unquote(out)] == []


@pytest.mark.parametrize("scrub", PATHS)
@pytest.mark.parametrize("text,expected", CHAINED)
def test_chained_credentials_stay_redacted(scrub, text: str, expected: str) -> None:
    assert scrub(text) == expected


def test_operator_hash_is_applied_once() -> None:
    opts = _PiiOpts(PiiLevel.SENSITIVE, hash_salt="s", extra_hash=frozenset({"session"}))
    # Both runs parse this URL query, so both hash it, each from the original value.
    out = _scrub_text("see /p?session=abc then token=zzz", opts)

    assert out == f"see /p?session={hashlib.sha256(b'sabc').hexdigest()} then token=REDACTED"


@pytest.mark.parametrize(
    "output,other,expected",
    [
        ("a Zq1qZ b", "a Zq1qZ b c", "a Zq1qZ b"),  # nothing the other run hides
        ("a Zq1qZ b", "a [Filtered] b", "a REDACTED b"),
        ("a Zq1qZ b", "a%3DZq1qZ%253Db", "a Zq1qZ b"),  # shown, only percent-encoded
        ("x%3DZq1qZ", "x=[Filtered]", "x%3DREDACTED"),  # hidden behind an escape
        (f"a {'f' * 64} b", "a b", f"a {'f' * 64} b"),  # a hash the scrubbing made
        ("a Zq*** b", "a b", "a Zq*** b"),  # what a mask keeps
        ("a pZq1qZ b", "a b", "a REDACTED b"),  # glued to a hidden word
    ],
)
def test_withhold(output: str, other: str, expected: str) -> None:
    assert withhold("a=Zq1qZ&b x", output, other) == expected


_NAMES = (
    "token password access_token secret api_key authorization signature code key sig "
    "session q id note next email phone z"
).split()
_VALUES = (
    "S S?x S#x S;x S,x S]x S}x S)x S|x S&x a?S a#S a;S a=S S%3Fx x%3FS S%26x "
    'http://h.test/p?z=S //u:S@h "S" \'S\' "a?b%20S" "S S" <S> [S] #S ?S /p#S S@h.test'
).split()
_SEPARATORS = ["&", ";", ",", "?", "#", " ", "\n", "|", ")", "]", "}", "(", "[", "{", '"', "'", "<"]
_SEPARATORS += [">", "=", ":", "/", ""]
_PREFIXES = [
    "",
    "https://h.test/p?",
    "https://h.test/p#",
    "https://u:pw@h.test/p?",
    "/path?",
    "callback?",
    "?",
    "#",
    "see https://h.test/p?a=1",
    "redirect:/s?",
    "//host/p?",
    "https%3A%2F%2Fh.test%2Fp%3F",
    "msg: ",
    '"url":"https://h/p?',
]
_RULES = [
    {},
    {"extra_mask": frozenset({"q", "next"}), "extra_hash": frozenset({"session", "id"})},
    {
        "extra_mask": frozenset({"token", "z"}),
        "extra_hash": frozenset({"password", "code", "email"}),
        "extra_drop": frozenset({"sig", "api_key"}),
    },
]


def _generated(seed: int, count: int) -> Iterator[tuple[str, list[str]]]:
    rng = random.Random(seed)
    for case in range(count):
        parts, secrets = [rng.choice(_PREFIXES)], []
        for index in range(rng.randint(1, 4)):
            secret = f"Zq{case}n{index}qZ"
            secrets.append(secret)
            value = rng.choice(_VALUES).replace("S", secret)
            parts.append(f"{rng.choice(_NAMES)}={value}{rng.choice(_SEPARATORS)}")
        yield "".join(parts), secrets


@pytest.mark.parametrize("level", [PiiLevel.BASIC, PiiLevel.SENSITIVE])
@pytest.mark.parametrize("rules", _RULES)
def test_generated_text_shows_nothing_either_pipeline_hides(level: PiiLevel, rules) -> None:
    opts = _PiiOpts(level, hash_salt="s", **rules)
    # The URL passes alone are the 0.1.0 pipeline; the bare pass in front of them,
    # with nothing withheld, is what showed the values.
    alone = replace(opts, bare_pass=False)
    in_front = replace(opts, bare_changes=[])
    leaks, repaired = [], 0
    for text, secrets in _generated(1, 3000):
        out = unquote(_scrub_text(text, opts))
        without = unquote(_scrub_text(text, alone))
        unmerged = unquote(_scrub_text(text, in_front))
        for secret in secrets:
            if secret in out and not (secret in without and secret in unmerged):
                leaks.append((text, secret, out))
            repaired += secret in unmerged and secret not in without

    assert leaks == []
    assert repaired  # the generator does produce the shapes this guards against


@pytest.mark.parametrize("unit", ["token=a#b&x=1 ", 'password=http://h/p?z=1&email=a";'])
def test_large_input_stays_linear(unit: str) -> None:
    text = unit * 3000
    start = time.perf_counter()

    scrub_span_text(text)

    assert time.perf_counter() - start < 5
