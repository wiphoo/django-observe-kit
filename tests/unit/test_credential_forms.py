"""Credential values written as ``name: value`` and similar forms in message text."""

from __future__ import annotations

import json
import logging
from collections.abc import Iterator
from typing import Any

import pytest

from observe_kit.log_sanitize import sanitize_record
from observe_kit.logging.config import RequestFormatter
from observe_kit.otel.sanitize import scrub_span_text
from observe_kit.pii_rules import PiiConfig, PiiLevel, get_pii_config, set_pii_config
from observe_kit.sentry.config import _PiiOpts, _scrub_text, scrub_event
from observe_kit.sentry.scrub.bare_credentials import redact_bare_credentials
from tests.unit.scaling import assert_scales_linearly

# (text, expected). Every expected text is also a fixed point.
FORMS = [
    ("jwt: abc.def.ghi", "jwt: REDACTED"),
    ("private_key: abc", "private_key: REDACTED"),
    ("secret_key: abc", "secret_key: REDACTED"),
    ('"user_password": "abc"', '"user_password": "REDACTED"'),
    ("passphrase = abc", "passphrase = REDACTED"),
    ("x-gitlab-token: abc", "x-gitlab-token: REDACTED"),
    ("x-gitlab-token=abc", "x-gitlab-token=REDACTED"),
    ("x-telegram-bot-api-secret-token: abc", "x-telegram-bot-api-secret-token: REDACTED"),
    ('{"password": "s3cr3t"}', '{"password": "REDACTED"}'),
    ("{'token': 's3cr3t'}", "{'token': 'REDACTED'}"),
    ('{"password": "a\\"b"}', '{"password": "REDACTED"}'),
    ('{"password": "p w", "token": "q"}', '{"password": "REDACTED", "token": "REDACTED"}'),
    ('{\\"password\\": \\"s3cr3t\\"}', '{\\"password\\": \\"REDACTED\\"}'),
    ("'password' => 's3cr3t'", "'password' => 'REDACTED'"),
    ("password: s3cr3t", "password: REDACTED"),
    ("login failed, Password: s3cr3t.", "login failed, Password: REDACTED."),
    ("password: a token: b", "password: REDACTED token: REDACTED"),
    ("password = s3cr3t", "password = REDACTED"),
    ("password= s3cr3t", "password= REDACTED"),
    ("run --password=s3cr3t now", "run --password=REDACTED now"),
    ("run --password s3cr3t now", "run --password REDACTED now"),
    ("Authorization: Bearer s3cr3t", "Authorization: Bearer REDACTED"),
    ("Authorization: Basic czNjcjN0", "Authorization: Basic REDACTED"),
    ("x-api-key: s3cr3t", "x-api-key: REDACTED"),
    ("x-api-key=s3cr3t", "x-api-key=REDACTED"),
    ("Cookie: a=s3cr3t; b=2", "Cookie: REDACTED"),
    ('{"cookie": "a=s3cr3t; b=2"}', '{"cookie": "REDACTED"}'),
    ("password: s3,cr3t&x;y", "password: REDACTED"),
    ("password: 'unclosed s3cr3t", "password: 'REDACTED"),
    ("password: (hunter2)", "password: (REDACTED)"),
    ("token: [abc]", "token: REDACTED"),
    ('{"token": ["a"]}', '{"token": REDACTED}'),
    ("token: {abc", "token: REDACTED"),
    ("password: {a: 1}", "password: REDACTED"),
    ('{"token": {"a": "s3cr3t"}}', '{"token": REDACTED}'),
    ("{'token': ['a', 's3cr3t'], 'x': 1}", "{'token': REDACTED, 'x': 1}"),
    ('token: {"a": "}", "b": "s3cr3t"} tail', "token: REDACTED tail"),
    ('token: ["a\\"]", "s3cr3t"] tail', "token: REDACTED tail"),
    ('token: ["a", "s3cr3t"', "token: REDACTED"),
    ('"token": [[[[[[[[["s3cr3t"]]]]]]]]]', '"token": REDACTED'),
    ("token: [a] b", "token: REDACTED b"),
    ("token: [" + "a" * 4093 + "] tail", "token: REDACTED tail"),
    ("token: [" + "a" * 4094 + "] tail", "token: REDACTED tail"),
    ("token: [" + "a" * 4095 + "] tail", "token: REDACTED"),
    ("token: " + "[" * 31 + "x" + "]" * 31 + " tail", "token: REDACTED tail"),
    ("password: Token abc", "password: REDACTED abc"),
    ("password: ApiKey abc", "password: REDACTED abc"),
    ("Authorization: Digest abc", "Authorization: Digest REDACTED"),
    ('token: digest username="u"', 'token: REDACTED username="u"'),
    ("token: [[[[a]]]] tail", "token: REDACTED tail"),
    ("token: " + "[" * 32 + "x" + "]" * 32 + " tail", "token: REDACTED tail"),
    ("token: " + "[" * 33 + "x" + "]" * 33 + " tail", "token: REDACTED"),
    ("password: ((((x))))", "password: ((((REDACTED))))"),
    ("password: ((((((((x))))))))", "password: ((((((((REDACTED))))))))"),
    ("password: (((((((((x)))))))))", "password: REDACTED"),
    ("token: Bearer abc", "token: Bearer REDACTED"),
    ("x-access-token: Bearer eyJ.abc.def", "x-access-token: Bearer REDACTED"),
    ("password: Negotiate abc", "password: Negotiate REDACTED"),
    ("Authorization: Negotiate abc", "Authorization: Negotiate REDACTED"),
    ("Authorization: ApiKey k1", "Authorization: ApiKey REDACTED"),
    ("X-Authorization: Token abc", "X-Authorization: Token REDACTED"),
    (
        'Proxy-Authorization: Digest username="u", cnonce="c", realm="r"',
        'Proxy-Authorization: Digest username="REDACTED", cnonce="REDACTED", realm="r"',
    ),
    (r'{\\"password\\": \\"s3cr3t\\"}', r'{\\"password\\": \\"REDACTED\\"}'),
    (r'{\\\\"password\\\\": \\\\"s3cr3t\\\\"}', r'{\\\\"password\\\\": \\\\"REDACTED\\\\"}'),
    ("password: a\\b", "password: REDACTED"),
    ("token: C:\\Users\\x", "token: REDACTED"),
    ("--password = x", "--password = REDACTED"),
    ("--password => x", "--password => REDACTED"),
    ("password: basic abc", "password: basic REDACTED"),
    (
        'Authorization: Digest username="u", realm="r", response="x"',
        'Authorization: Digest username="REDACTED", realm="r", response="REDACTED"',
    ),
    ('Cookie: a=1; b="x" y', "Cookie: REDACTED"),
    ("{'token': 'a\\'b'}", "{'token': 'REDACTED'}"),
]

# Text the new rule leaves alone, and that no pass changes.
KEPT = [
    "Please enter your password",
    "password == expected",
    "password:",
    "password:\nnext line",
    "token: None",
    "token = null",
    "password: [Filtered]",
    "password: REDACTED",
    "password: None, next",
    "token: %s)",
    "token: {token}, next",
    "password: [Filtered].",
    'Authorization: Digest realm="r"',
    "password: %s",
    "token: {token}",
    "secret: ***",
    "Authorization header missing",
    "Missing header: authorization",
    "my_password: x",
    "x-password: x",
    "cfg.password: x",
    "code: 404",
    "key: user:1",
]
# URL query pairs belong to the URL passes: the new rule never touches them.
URL_OWNED = {
    "GET /p?token=x&page=2": "GET /p?token=REDACTED&page=2",
    "?page=2&x-api-key=x": "?page=2&x-api-key=x",
    "GET /p?a=1&x-token=x": "GET /p?a=1",
}


@pytest.fixture(autouse=True)
def _basic() -> Iterator[None]:
    original = get_pii_config()
    set_pii_config(PiiConfig(levels={"logs": "BASIC", "otel": "BASIC"}))
    yield
    set_pii_config(original)


def _log_message(text: str) -> str:
    record = logging.LogRecord("app", logging.ERROR, __file__, 1, text, None, None)
    return sanitize_record(record, format_exception=str).getMessage()


def _sentry_text(text: str) -> str:
    return _scrub_text(text, _PiiOpts(level=PiiLevel.BASIC))


SCRUBBERS = pytest.mark.parametrize(
    "scrub", [scrub_span_text, _log_message, _sentry_text], ids=["otel", "logs", "sentry"]
)


@SCRUBBERS
@pytest.mark.parametrize(("text", "expected"), FORMS)
def test_form_is_redacted(scrub: Any, text: str, expected: str) -> None:
    assert scrub(text) == expected
    assert scrub(expected) == expected


@SCRUBBERS
@pytest.mark.parametrize("text", KEPT)
def test_other_text_is_left_alone(scrub: Any, text: str) -> None:
    assert scrub(text) == text


@pytest.mark.parametrize("text", [*KEPT, *URL_OWNED])
def test_unchanged_text_keeps_identity(text: str) -> None:
    # A new but equal string makes the log-record pass hash a field twice.
    fresh = "".join(list(text))

    assert redact_bare_credentials(fresh) is fresh


@SCRUBBERS
@pytest.mark.parametrize(
    "text",
    [
        '{"password": "a\\"b"}',
        "{'token': 'a\\'b'}",
        '{\\"password\\": \\"v\\"}',
        '{"password": "unclosed',
        '{"password": "has a space inside"}',
        '{"password": "a\\"b\\"c", "x": 1}',
    ],
)
def test_quoted_value_leaves_no_tail(scrub: Any, text: str) -> None:
    out = scrub(text)

    assert "REDACTED" in out
    for tail in ("b", "c", "space", "inside", "unclosed"):
        assert tail not in out.replace("REDACTED", "")


@SCRUBBERS
@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ('{"password": "a", "token": "b"}', '{"password": "REDACTED", "token": "REDACTED"}'),
        ("password: a token: b", "password: REDACTED token: REDACTED"),
        ("--password a --token b", "--password REDACTED --token REDACTED"),
    ],
)
def test_two_credentials_in_one_text(scrub: Any, text: str, expected: str) -> None:
    assert scrub(text) == expected


@SCRUBBERS
@pytest.mark.parametrize(("text", "expected"), URL_OWNED.items())
def test_the_url_passes_own_query_pairs(scrub: Any, text: str, expected: str) -> None:
    assert scrub(text) == expected


def test_operator_rules_on_url_queries_are_decided_by_the_url_passes() -> None:
    opts = _PiiOpts(level=PiiLevel.BASIC, extra_mask=frozenset({"token"}))

    assert _scrub_text("GET /cb?a=1&token=s3cr3t", opts) == "GET /cb?a=1&token=s3%2A%2A%2A"


def test_the_pass_does_not_touch_url_query_pairs() -> None:
    from observe_kit.sentry.scrub.credential_forms import redact_credential_forms

    for text in URL_OWNED:
        assert redact_credential_forms(text) is text


@pytest.mark.parametrize("text", [text for text, _ in FORMS])
def test_formatting_twice_changes_nothing_more(text: str) -> None:
    once = redact_bare_credentials(text)

    assert redact_bare_credentials(once) == once


# One test per output, through the real formatters (the real SDK is in the sentry file).


def test_json_log_line() -> None:
    record = logging.LogRecord(
        "p", logging.ERROR, __file__, 1, "bad: %s", ("password: s3cr3t",), None
    )

    line = RequestFormatter().format(record)

    assert "s3cr3t" not in line
    assert json.loads(line)["message"] == "bad: password: REDACTED"


def test_otel_span_text() -> None:
    assert scrub_span_text("run --password=s3cr3t") == "run --password=REDACTED"
    assert scrub_span_text("Authorization: Bearer s3cr3t") == "Authorization: Bearer REDACTED"


def test_sentry_event_message_exception_breadcrumb_params() -> None:
    event = {
        "message": "password: s3cr3t",
        "exception": {"values": [{"type": "ValueError", "value": "{'token': 's3cr3t'}"}]},
        "breadcrumbs": {"values": [{"message": "Authorization: Bearer s3cr3t"}]},
        "logentry": {
            "message": "bad: %s",
            "formatted": "bad: --password=s3cr3t",
            "params": ["x-api-key: s3cr3t"],
        },
    }

    result = scrub_event(event, None, PiiLevel.BASIC)

    assert "s3cr3t" not in json.dumps(result)
    assert result["logentry"]["message"] == "bad: %s"


def test_params_keep_the_whole_text_rule_for_attached_data() -> None:
    event = {
        "logentry": {
            "message": "bad: %s",
            "formatted": "bad: x",
            "params": ['{"password": "s3cr3t", "user": "bob"}'],
        }
    }

    assert scrub_event(event, None, PiiLevel.BASIC)["logentry"]["params"] == ["[Filtered]"]

    event = {
        "logentry": {"message": "bad: %s", "formatted": "bad: x", "params": ["password: s3cr3t"]}
    }

    assert scrub_event(event, None, PiiLevel.BASIC)["logentry"]["params"] == ["password: REDACTED"]


# Generated texts: one unique canary value per text, in every written form.
_GENERATED_FORMS = {
    "json": '{"%s": "%s"}',
    "json-bare": '{"%s": %s}',
    "dict": "{'%s': '%s'}",
    "colon": "%s: %s",
    "spaced=": "%s = %s",
    "flag=": "run --%s=%s",
    "flag-space": "run --%s %s now",
    "eq": "%s=%s",
    "eq-quoted": "%s='%s'",
    "arrow": "'%s' => '%s'",
    "escaped": r"{\"%s\": \"%s\"}",
    "colon-quoted": "%s: '%s'",
    "colon-dquoted": '%s: "%s"',
}


def _generated_texts() -> list[tuple[str, str, bool]]:
    """(text, canary, owned by the URL passes) for every form, name, prefix and suffix."""
    from observe_kit.conf import BODY_SECRET_KEYS, DROP_HEADERS

    texts = []
    for form, template in _GENERATED_FORMS.items():
        for name in sorted(BODY_SECRET_KEYS | DROP_HEADERS):
            for prefix in ("", "bad: ", "?x=1&", "("):
                for suffix in ("", " ok", ", retry", "."):
                    canary = f"ZQ{len(texts)}SECRET"
                    # A quoted value after ``name=`` is the URL passes' only for header names.
                    owned = prefix == "?x=1&" and (
                        form == "eq" or (form == "eq-quoted" and name not in BODY_SECRET_KEYS)
                    )
                    texts.append((prefix + template % (name, canary) + suffix, canary, owned))
    return texts


def test_no_canary_survives_a_generated_form() -> None:
    texts = _generated_texts()
    unredacted = [
        text
        for text, canary, owned in texts
        if canary in redact_bare_credentials(text) and not owned
    ]

    assert len(texts) > 5000
    assert not unredacted, f"{len(unredacted)} unredacted, such as {unredacted[:5]}"


def test_url_owned_generated_pairs_are_left_to_the_url_passes() -> None:
    from observe_kit.sentry.scrub.credential_forms import redact_credential_forms

    for text, _, owned in _generated_texts():
        if owned:
            assert redact_credential_forms(text) is text


_HOSTILE_UNITS = [
    "password: x ",
    "password: ",
    'password: \\"' + 'a\\"' * 50 + " ",
    "password: \\'" + "a\\\\" * 50 + " ",
    'password: \\\\\\"' + '\\"' * 50 + " ",
    'password: "a"' * 5 + ' "a"b' * 5 + " ",
    "authorization: digest " + 'username="\\"' * 20 + " ",
    "password" + " " * 64 + "x ",
    '"password": "',
    "--password ",
    "authorization: bearer ",
    '{\\"password\\": \\"',
    "cookie: ",
    "password = ",
    "password: '" + "\\a" * 40 + " ",
    "password: " + "x" * 1000,
    "password" + " " * 100000 + "\n",
    "tokenpasswordsecret",
]


@pytest.mark.parametrize("unit", _HOSTILE_UNITS)
def test_forms_scale_linearly(unit: str) -> None:
    from observe_kit.sentry.scrub.credential_forms import redact_credential_forms

    assert_scales_linearly(
        lambda n: unit * n, redact_credential_forms, max(2, 2_000_000 // len(unit))
    )


# Ordinary text that has the shape of a credential: the word after the name is redacted.
ORDINARY_CHANGED = {
    "password: required": "password: REDACTED",
    "Invalid password: too short": "Invalid password: REDACTED short",
    "token: expired": "token: REDACTED",
    "secret: not set": "secret: REDACTED set",
    "Failed to refresh token: connection reset": "Failed to refresh token: REDACTED reset",
    "def f(token: str)": "def f(token: REDACTED)",
    "authorization: required": "authorization: REDACTED",
    "x-api-key: missing": "x-api-key: REDACTED",
    "Cookie: sessionid=abc; csrftoken=def": "Cookie: REDACTED",
    'client_secret = os.environ["X"]': 'client_secret = REDACTED"X"]',
}
ORDINARY_UNCHANGED = [
    "Please enter your password",
    "Missing header: authorization",
    "Authorization header missing",
    "token: None",
    "password: [Filtered]",
    "password == expected",
    "password:",
]


@pytest.mark.parametrize(("text", "expected"), ORDINARY_CHANGED.items())
def test_ordinary_text_of_this_shape_is_redacted(text: str, expected: str) -> None:
    assert redact_bare_credentials(text) == expected


@pytest.mark.parametrize("text", ORDINARY_UNCHANGED)
def test_ordinary_text_without_a_value_is_kept(text: str) -> None:
    fresh = "".join(list(text))

    assert redact_bare_credentials(fresh) is fresh


_RUN_PREFIXES = [
    "password: ",
    "password",
    '"password": ',
    "--password ",
    "authorization: ",
    "authorization: digest ",
    "cookie: ",
    "token = ",
    "x-api-key=",
]
_RUN_CHARS = ["\\", '"', "'", ":", " ", "\t", "-", "(", "[", "{", "=", ">", "<", ",", ".", ";"]


@pytest.mark.parametrize("char", _RUN_CHARS)
@pytest.mark.parametrize("prefix", _RUN_PREFIXES)
def test_a_long_run_after_a_name_scales_linearly(prefix: str, char: str) -> None:
    from observe_kit.sentry.scrub.credential_forms import redact_credential_forms

    # Small enough that a quadratic rule fails in seconds instead of running for minutes.
    assert_scales_linearly(lambda n: prefix + char * n, redact_credential_forms, 20_000)


@pytest.mark.parametrize("char", ["\\", '"', "(", " "])
@pytest.mark.parametrize("prefix", ["password: ", "password", '"password": '])
def test_a_long_run_after_a_name_is_fast(prefix: str, char: str) -> None:
    import time

    text = prefix + char * 30_000
    started = time.perf_counter()

    redact_bare_credentials(text)

    assert time.perf_counter() - started < 1


_BRACKET_UNITS = [
    "token: [",
    "token: {",
    "token: (",
    'token: ["',
    "token: [a, ",
    'token: {"a": ',
    'token: ["a\\" ',
    "token: [[]",
    "token: [" + "[" * 100,
    "token: [" + '"a",' * 50,
]


@pytest.mark.parametrize("unit", _BRACKET_UNITS)
@pytest.mark.parametrize("size", [1_000_000, 2_000_000])
def test_bracketed_values_scale_linearly(unit: str, size: int) -> None:
    from observe_kit.sentry.scrub.credential_forms import redact_credential_forms

    assert_scales_linearly(
        lambda n: (unit * (n // len(unit) + 1))[:n], redact_credential_forms, size
    )


_IDEMPOTENCE_NAMES = ["token", "password", "x-api-key", "Authorization", "cookie", "secret"]
_IDEMPOTENCE_SEPARATORS = [": ", " = ", "=", ":", " => ", '": ', "': ", '\\": ', "--", '\\\\\\": ']
_IDEMPOTENCE_VALUES = [
    "x",
    "[1,2]",
    "[1,2]x",
    "[1,2]x.y,",
    "[1,2]#frag",
    '{"a": 1}',
    '{"a": 1}x',
    '{"a": "}"}z',
    '["a\\"]", "b"]tail',
    '{"a": {"b": [1, {"c": "d"}]}}!',
    "[[[[a]]]]b",
    "[unclosed",
    '{"a": "unclosed',
    "{a}",
    "{}",
    "(x)",
    "(((x)))y",
    '\\"abc\'def\\"',
    '\\"a\\\\b\\" tail',
    '\\\\\\"a\\\\\\" x',
    '"a\\\\"b"',
    "'a\\'b'c",
    "((((((((((x",
    "Bearer abc",
    "basic abc]",
    'Digest username="u", realm="r"',
    "None,",
    "a\\b",
    "'q 1'",
    "[1],[2]",
    "DPoP abc.def.ghi",
    'OAuth oauth_token="x", oauth_signature="y" tail',
    "Hawk id=a, mac=b",
    "abc123 rejected",
    "[1];{2}",
    "x,[2]",
    "x;{2}",
    "x,{2},y",
    '{"a": [1]},{"x":1}',
    '[1],\\"a\\"',
    '\\"a\\\\" b\\"',
    '\\"abc\'def\\"',
    '"a\\\\"b" tail',
    'realm="a\\"b", username="u", response="r"',
    "Digest username*=UTF-8''J%C3%A4, response=\"r\"",
    '"q 1"x',
]
_IDEMPOTENCE_SURROUNDS = [
    ("", ""),
    ("bad: ", " tail"),
    ("{", "}"),
    ("(", ")"),
    ('"', '"'),
    ("a ", "\nnext"),
]


def _idempotence_texts() -> list[str]:
    import random

    rng = random.Random(26)
    texts = []
    for name in _IDEMPOTENCE_NAMES:
        for separator in _IDEMPOTENCE_SEPARATORS:
            for value in _IDEMPOTENCE_VALUES:
                for before, after in _IDEMPOTENCE_SURROUNDS:
                    texts.append(f"{before}{name}{separator}{value}{after}")
    while len(texts) < 40_000:
        parts = []
        for _ in range(rng.randint(1, 3)):
            parts.append(rng.choice(_IDEMPOTENCE_NAMES) + rng.choice(_IDEMPOTENCE_SEPARATORS))
            parts.append(rng.choice(_IDEMPOTENCE_VALUES))
            parts.append(rng.choice([" ", ", ", "\n", "", " and ", "; "]))
        texts.append("".join(parts))
    return texts


def test_the_rule_is_idempotent() -> None:
    texts = _idempotence_texts()
    changed = []
    for text in texts:
        once = redact_bare_credentials(text)
        if redact_bare_credentials(once) != once:
            changed.append((text, once))

    assert len(texts) >= 40_000
    assert not changed, f"{len(changed)} not idempotent, such as {changed[:5]}"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("token: [1,2]x", "token: REDACTED"),
        ("token: [1,2]#frag tail", "token: REDACTED tail"),
        ('token: {"a": 1}z, next', "token: REDACTED, next"),
        ('{"token": ["a"]}', '{"token": REDACTED}'),
        ("token: [1,2] x", "token: REDACTED x"),
        ("token: [1,2]&other=1", "token: REDACTED"),
        ("token: [1,2]@example.com", "token: REDACTED"),
        ("token: [1,2]&other=1 x", "token: REDACTED x"),
        ("token: [1] x", "token: REDACTED x"),
        ('{"token": [1]},{"x":1}', '{"token": REDACTED},{"x":1}'),
        ('{"token": [1]},[2]', '{"token": REDACTED},[2]'),
        ("[token: [1]]", "[token: REDACTED]"),
        ("token: [1]y[2]", "token: REDACTED]"),
        ('token: {"a": 1} {"b": 2}', 'token: REDACTED {"b": 2}'),
        ("token: [a\nb] tail", "token: REDACTED\nb] tail"),
    ],
)
def test_text_glued_to_a_container_is_part_of_the_value(text: str, expected: str) -> None:
    assert redact_bare_credentials(text) == expected


_AWKWARD_VALUES = [
    "abc'CANARY",
    'a"CANARY',
    "a\\CANARY",
    "a\\\\CANARY",
    "a\\'CANARY",
    'a\\"CANARY',
    "a'b\"c\\dCANARY",
    "CANARY\\",
    "CANARY'",
    'CANARY"',
    "CANARY\\\\",
    "a b CANARY, c",
]


def _encodings(value: str) -> list[str]:
    import json

    data = {"password": value}
    once = json.dumps(data)
    twice = json.dumps(once)
    return [
        once,
        twice,
        json.dumps(twice),
        repr(data),
        repr(once),
        repr(twice),
        repr({"outer": once, "x": 1}),
        str({"outer": twice}),
        f"failed: {twice} tail",
        f"{twice}",
        f"x {json.dumps(twice)} and more 'text\"",
        once + "\\",
        twice + "\\'",
    ]


@pytest.mark.parametrize("value", _AWKWARD_VALUES)
def test_encoded_values_leave_no_suffix(value: str) -> None:
    for text in _encodings(value):
        out = redact_bare_credentials(text)
        assert "CANARY" not in out, (text, out)
        assert redact_bare_credentials(out) == out, (text, out)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (r"""{\"password\": \"abc'def\"}""", r"""{\"password\": \"REDACTED\"}"""),
        (
            r"""{\"password\": \"a\\b c\"}, \"x\": 1""",
            r"""{\"password\": \"REDACTED\"}, \"x\": 1""",
        ),
        (
            r"""{\\\"password\\\": \\\"a\\\\\\\"b\\\"} tail""",
            r"""{\\\"password\\\": \\\"REDACTED\\\"} tail""",
        ),
        ('password: "C:\\\\" tail', 'password: "REDACTED'),
        ('{"password": "a\\\\"b"}', '{"password": "REDACTED"}'),
        (
            r"""Authorization: Digest realm="a\"b", username="alice", response="d", cnonce="c" """,
            r"""Authorization: Digest realm="a\"b", username="REDACTED", response="REDACTED", """
            r"""cnonce="REDACTED" """,
        ),
    ],
)
def test_escaped_quotes_end_only_at_the_matching_escaped_quote(text: str, expected: str) -> None:
    assert redact_bare_credentials(text) == expected


_JOINERS = [",", ";"]
_BRACKETS = ["[2]", "{2}", '{"x":1}']
_FAMILY_NAMES = [
    "token",
    "password",
    "jwt",
    "private_key",
    "secret_key",
    "passphrase",
    "auth_token",
    "user_password",
    "db_password",
    "email_host_password",
    "aws_secret_access_key",
    "aws_session_token",
    "x-gitlab-token",
    "x-telegram-bot-api-secret-token",
]
_FAMILY_VALUES = ["[1]", "{1}", '{"a": [1]}', "x", "abc", "x.y", "(x)"]


def _bracket_family() -> list[str]:
    texts = []
    for name in _FAMILY_NAMES:
        for value in _FAMILY_VALUES:
            for joiner in _JOINERS:
                for bracket in _BRACKETS:
                    texts += [
                        f"{name}: {value}{joiner}{bracket}",
                        f"{name}: {value}{joiner}{bracket}{joiner}{value}",
                        f'{{"{name}": {value}}}{joiner}{bracket}',
                        f"{name}={value}{joiner}{bracket} tail",
                        f"a{joiner}{bracket} {name}: {value}{joiner} {bracket}",
                        f"{name} = {value}{joiner}{bracket}{value}",
                        f"--{name} {value}{joiner}{bracket}",
                        f'"{name}": "{value}"{joiner}{bracket}',
                        f"{name}: {value}{joiner}{bracket} {name}: {value}{joiner}{bracket}",
                    ]
    return texts


def test_a_comma_or_semicolon_before_a_bracket_is_idempotent() -> None:
    texts = _bracket_family()
    changed = [
        t
        for t in texts
        if redact_bare_credentials(redact_bare_credentials(t)) != redact_bare_credentials(t)
    ]

    assert len(texts) >= 4800
    assert not changed, f"{len(changed)} not idempotent, such as {changed[:5]}"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("token: [1],[2]", "token: REDACTED,[2]"),
        ("token: [1];{2}", "token: REDACTED;{2}"),
        ("token: x,[2]", "token: REDACTED,[2]"),
        ("token: x;{2}", "token: REDACTED;{2}"),
        ('{"token": [1]},{"x":1}', '{"token": REDACTED},{"x":1}'),
        ("token: x,y", "token: REDACTED"),
        ("Authorization: DPoP eyJhbGci.payload.sig", "Authorization: REDACTED"),
        (
            'Authorization: OAuth oauth_token="x", oauth_signature="y" tail',
            "Authorization: REDACTED",
        ),
        (
            "Proxy-Authorization: AWS4-HMAC-SHA256 Credential=a/b, Signature=c",
            "Proxy-Authorization: REDACTED",
        ),
        ("x-authorization: Hawk id=a, mac=b\nnext line", "x-authorization: REDACTED\nnext line"),
        ("Authorization: abc123 rejected", "Authorization: REDACTED"),
        ("Authorization: Bearer abc rejected", "Authorization: Bearer REDACTED rejected"),
        ("token: DPoP abc", "token: REDACTED abc"),
        ('password: "a"b" tail', 'password: "REDACTED" tail'),
        ("password: 'a'b' tail", "password: 'REDACTED' tail"),
        ('password: "a" b', 'password: "REDACTED" b'),
        ('{\\"password\\": \\"abc\\\'def\\"}', '{\\"password\\": \\"REDACTED\\"}'),
        ("{\\'password\\': \\'abc\\\"def\\'}", "{\\'password\\': \\'REDACTED\\'}"),
        ("Authorization: BEARER x", "Authorization: BEARER REDACTED"),
        ("authorization:bearer x", "authorization:bearer REDACTED"),
        ("Authorization:DPoP abc.def", "Authorization:REDACTED"),
        ("Proxy-Authorization: NTLM TlRMTVNT", "Proxy-Authorization: REDACTED"),
        ("see Authorization: DPoP a.b.c", "see Authorization: REDACTED"),
        ("Authorization: DPoP a.b.c and Authorization: Bearer d", "Authorization: REDACTED"),
        ("Authorization: Bearer", "Authorization: REDACTED"),
        (
            'Authorization: Digest realm="r", odd-key.x=1, response="d", cnonce="c"',
            'Authorization: Digest realm="r", REDACTED',
        ),
        (
            'Authorization: Digest realm="r", ?=1, response="d" tail',
            'Authorization: Digest realm="r", REDACTED',
        ),
        ('Authorization: Digest realm="r" tail', 'Authorization: Digest realm="r" tail'),
        ('Authorization: Digest realm="r", ', 'Authorization: Digest realm="r", '),
        ("token: x;y", "token: REDACTED"),
        (
            'Authorization: Digest realm="r", username*=UTF-8\'\'J%C3%A4, response="d", cnonce="c"',
            'Authorization: Digest realm="r", username*=REDACTED, response="REDACTED", '
            'cnonce="REDACTED"',
        ),
    ],
)
def test_a_bare_word_and_a_container_end_at_a_comma_before_a_bracket(
    text: str, expected: str
) -> None:
    assert redact_bare_credentials(text) == expected
