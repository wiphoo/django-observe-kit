"""Credential names in attached lists and attached text are redacted."""

import json
from typing import Any, Callable, Dict, List

import pytest
import sentry_sdk

from observe_kit.pii_rules import PiiLevel
from observe_kit.sentry.config import _names_a_credential, scrub_event
from tests.unit.test_sentry_app_data_credentials import _capture

SECRET = "hunter2-RAW"
KEEP = "keep-me"
NAMES = ["password", "token", "authorization", "cookie", "x-api-key", "Stripe-Signature"]

SHAPES: Dict[str, Callable[[str], Any]] = {
    "variant-a": lambda n: {n: SECRET, "sib": KEEP},
    "variant-b": lambda n: [[n, SECRET], ["k", KEEP]],
    "variant-c": lambda n: ((n, SECRET), ("k", KEEP)),
    "variant-d": lambda n: [[n, SECRET], "junk", ["k", KEEP]],
    "variant-e": lambda n: [n, SECRET],
    "variant-f": lambda n: ["a", n, SECRET, KEEP],
    "variant-g": lambda n: {(n, SECRET), ("k", KEEP)},
    "variant-h": lambda n: frozenset({(n, SECRET), ("k", KEEP)}),
}
# (event builder, attach through the SDK)
PLACES: Dict[str, Callable[[Any], Dict[str, Any]]] = {
    "slot": lambda v: {"extra": {"form": v}},
    "free": lambda v: {"extra": {"other": v}},
    "context": lambda v: {"contexts": {"c": {"other": v}}},
    "breadcrumb": lambda v: {"breadcrumbs": {"values": [{"data": {"other": v}}]}},
    "body": lambda v: {"request": {"data": v}},
}


def _attach(place: str, value: Any) -> Callable[[Any], None]:
    if place in ("slot", "free"):
        key = "form" if place == "slot" else "other"
        return lambda s: s.set_extra(key, value)
    if place == "context":
        return lambda s: s.set_context("c", {"other": value})
    return lambda s: sentry_sdk.add_breadcrumb(category="x", data={"other": value})


def _check(shape: str, out: Any) -> None:
    text = json.dumps(out, default=str)
    assert SECRET not in text
    if shape not in ("variant-e",):
        assert KEEP in text


@pytest.mark.parametrize("name", NAMES)
@pytest.mark.parametrize("shape", SHAPES)
@pytest.mark.parametrize("place", PLACES)
def test_credential_redaction_variants_a(place: str, shape: str, name: str) -> None:
    # A request body reaches the scrubber as JSON or form data.
    if place == "body" and shape in ("variant-g", "variant-h"):
        return
    event = PLACES[place](SHAPES[shape](name))
    out = scrub_event(event, level=PiiLevel.BASIC)
    _check(shape, out)
    assert scrub_event(out, level=PiiLevel.BASIC) == out


@pytest.mark.parametrize("name", ["password", "x-api-key"])
@pytest.mark.parametrize("shape", SHAPES)
@pytest.mark.parametrize("place", ["slot", "free", "context", "breadcrumb"])
def test_attached_data_through_the_sdk_variants(place: str, shape: str, name: str) -> None:
    (sent,) = _capture(_attach(place, SHAPES[shape](name)))
    _check(shape, sent)


@pytest.mark.parametrize(
    "value",
    [["alpha", "beta"], ["a", "password"], ["password", ""], ["password", None], ["password"]],
)
def test_list_items_without_a_name_are_unchanged(value: List[Any]) -> None:
    out = scrub_event({"extra": {"other": value}}, level=PiiLevel.BASIC)
    assert out["extra"]["other"] == value


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (["password", "username"], ["password", "[Filtered]"]),
        (("password1", "password2"), ["password1", "[Filtered]"]),
        (["token", ["x"]], ["token", "[Filtered]"]),
        (["token", {"a": 1}], ["token", "[Filtered]"]),
        (["authorization", "GET"], ["authorization", "[Filtered]"]),
    ],
)
def test_list_following_a_name_is_redacted(value: Any, expected: Any) -> None:
    out = scrub_event({"extra": {"other": value}}, level=PiiLevel.BASIC)
    assert out["extra"]["other"] == expected


@pytest.mark.parametrize("name", [b"password", bytearray(b"token"), "Password", "b'secret'"])
def test_credential_names_in_other_spellings(name: Any) -> None:
    out = scrub_event({"extra": {"other": [name, SECRET, KEEP]}}, level=PiiLevel.BASIC)
    assert out["extra"]["other"][1:] == ["[Filtered]", KEEP]


def test_consecutive_names_are_each_decided_on_the_original_items() -> None:
    event = {"extra": {"other": ["password", "token", SECRET, KEEP]}}
    out = scrub_event(event, level=PiiLevel.BASIC)
    assert out["extra"]["other"] == ["password", "[Filtered]", "[Filtered]", KEEP]
    assert scrub_event(out, level=PiiLevel.BASIC) == out


def test_the_callers_objects_are_not_changed() -> None:
    inner = ["token", SECRET]
    value = ["password", inner, ["k", KEEP]]
    event = {"extra": {"other": value}}
    scrub_event(event, level=PiiLevel.BASIC)
    assert value == ["password", ["token", SECRET], ["k", KEEP]]
    assert inner == ["token", SECRET]


def test_operator_hash_rule_on_a_slot_list_applies_once() -> None:
    event = {"extra": {"form": [["password", "x"], ["k", KEEP]]}}
    out = scrub_event(
        event, None, PiiLevel.SENSITIVE, hash_salt="pepper", extra_hash=frozenset({"password"})
    )
    value = out["extra"]["form"][0][1]
    assert isinstance(value, str) and len(value) == 64
    assert out["extra"]["form"][1] == ["k", KEEP]


@pytest.mark.parametrize(
    "rules",
    [
        {"extra_drop": frozenset({"password"})},
        {"extra_mask": frozenset({"password"})},
        {"extra_hash": frozenset({"password"})},
    ],
)
def test_operator_rules_do_not_apply_to_the_item_after_a_name_in_a_list(
    rules: Dict[str, Any],
) -> None:
    event = {"extra": {"other": ["a", "password", SECRET]}}
    out = scrub_event(event, None, PiiLevel.SENSITIVE, hash_salt="pepper", **rules)
    assert out["extra"]["other"] == ["a", "password", "[Filtered]"]


class _Unequal:
    def __eq__(self, other: object) -> bool:
        raise ValueError("not comparable")

    __hash__ = None  # type: ignore[assignment]


def test_an_item_that_cannot_be_compared_after_a_name_does_not_raise() -> None:
    item = _Unequal()
    out = scrub_event({"extra": {"other": ["password", item]}}, level=PiiLevel.BASIC)
    assert out["extra"]["other"][0] == "password"


def test_an_empty_bytes_item_after_a_name_is_redacted() -> None:
    out = scrub_event({"extra": {"other": ["password", b""]}}, level=PiiLevel.BASIC)
    assert out["extra"]["other"] == ["password", "[Filtered]"]


class _NoLower(str):
    def lower(self) -> str:
        raise RuntimeError("lower")


def test_long_items_are_not_examined_as_names() -> None:
    assert _names_a_credential(_NoLower("x" * 65)) is False
    with pytest.raises(RuntimeError):
        _names_a_credential(_NoLower("x" * 64))


# --- attached text ---------------------------------------------------------------------------

TEXT_SECRET = "SECRETVALUE"


def _variant_ids(count: int) -> List[str]:
    letters = "abcdefghijklmnopqrstuvwxyz"
    return [
        "variant-" + (letters[i] if i < 26 else letters[i // 26 - 1] + letters[i % 26])
        for i in range(count)
    ]


def _escaped(text: str, levels: int) -> str:
    for _ in range(levels):
        text = json.dumps(text)[1:-1]
    return text


def _shown_n(text: str, levels: int) -> str:
    for _ in range(levels):
        text = repr(text)
    return text


_S = TEXT_SECRET
_DICT = "{'password': '%s', 'k': 'v'}" % _S
_TEXT_PAYLOADS: List[str] = [
    "{'password': '%s'}" % _S,
    '{"password": "%s"}' % _S,
    _DICT,
    "[['password', '%s'], ['k', 'v']]" % _S,
    "[(b'password', b'%s')]" % _S,
    "{'a': {'Token': ['%s']}, 'k': 1}" % _S,
    "[['api_key', '%s" % _S,
    "{'password': 'a\\'%s'}" % _S,
    "  [['password', '%s']]" % _S,
    "[[bytearray(b'password'), '%s']]" % _S,
    repr(_DICT),
    repr(repr(_DICT)),
    "  \n" + _DICT,
    "payload: " + _DICT,
    "OrderedDict([('password', '%s'), ('k', 'v')])" % _S,
    "frozenset({('password', '%s')})" % _S,
    "defaultdict(<class 'str'>, {'password': '%s'})" % _S,
    "<QueryDict: {'password': ['%s']}>" % _S,
    "<Foo {'password': '%s'}>" % _S,
    "<Foo [['password', '%s']]>" % _S,
    "Cred(user='bob', password='%s')" % _S,
    'Cred(user="bob", password="%s")' % _S,
    "Cred(user='bob', token = '%s')" % _S,
    "{'PASSWORD': '%s'}" % _S,
    '{"Authorization": "Bearer %s"}' % _S,
    "{'x-api-key': '%s', 'k': 'v'}" % _S,
    "{'Stripe-Signature': '%s'}" % _S,
    "{'TO\u212aEN': '%s'}" % _S,
    "{'password' : '%s'}" % _S,
    "{'password':\n'%s'}" % _S,
    "('password', '%s')" % _S,
    "name='bob' client_secret='%s'" % _S,
    "x [{'a': 1}, {'id_token': '%s'}] y" % _S,
    '{"a": "{\\"password\\": \\"%s\\"}"}' % _S,
]
_TEXT_PAYLOADS += [_escaped('{"password": "%s"}' % _S, n) for n in range(1, 9)]
_TEXT_PAYLOADS += [_escaped("{'password': '%s'}" % _S, n) for n in range(1, 4)]
_TEXT_PAYLOADS += [_shown_n("{'password': '%s'}" % _S, n) for n in range(2, 8)]
_TEXT_IDS = _variant_ids(len(_TEXT_PAYLOADS))


def _frame_event(text: str) -> Dict[str, Any]:
    return {
        "extra": {"form": text},
        "exception": {"values": [{"stacktrace": {"frames": [{"vars": {"f": text}}]}}]},
    }


@pytest.mark.parametrize("level", [PiiLevel.BASIC, PiiLevel.SENSITIVE])
@pytest.mark.parametrize("text", _TEXT_PAYLOADS, ids=_TEXT_IDS)
def test_text_redaction_variants(text: str, level: PiiLevel) -> None:
    out = scrub_event(_frame_event(text), level=level)
    assert TEXT_SECRET not in json.dumps(out, default=str)
    assert scrub_event(out, level=level) == out


_UNCHANGED_TEXTS = [
    '{"token_type": "bearer", "expires_in": 3600}',
    "{'session': 'abc', 'code': 404}",
    "id,name,password,email",
    "Please reset your password, then log in",
    "https://h/p?token=REDACTED&a=1",
    "https://h/p?token=REDACTED&password=REDACTED",
    "retry(token=abc)",
    "['username', 'password']",
    "plain text mentioning the password policy",
    "{'user_password': 'x'}",
    "password",
    "'password'",
    "b'password'",
    "password: 'x'",
    "user_password='x'",
    "csrf_token='x'",
    "password=hunter2",
    "password=12345",
    "password=['x']",
    "password=SecretStr('x')",
    "password=bytes_value",
    "password=rb'x'",
    "password=u'x'",
    "password=bytearray( b'x')",
    "x-password='x'",
    "my-token='x'",
    "user--password='x'",
    "---password='x'",
]


@pytest.mark.parametrize("text", _UNCHANGED_TEXTS, ids=_variant_ids(len(_UNCHANGED_TEXTS)))
def test_text_without_a_name_is_unchanged(text: str) -> None:
    assert scrub_event({"extra": {"form": text}})["extra"]["form"] == text


_WHOLE_TEXTS = [
    '{"token": null, "user": "bob"}',
    '{"signature": false, "ok": true}',
    "{'secret': False, 'name': 'bob'}",
    "['password', 'username']",
    "The 'password', 'email' fields are required",
    "retry(token='abc', times=3)",
    "{'password': ''}",
    "{'password': None}",
    "{'password': '[Filtered]'}",
    '{"field": "password", "status": "ok"}',
    "['a', 'password', 'b']",
    "password=\\'x\\'",
    "Cred(user='bob', password='hunter2')",
    "password=b'x'",
    "password = bytearray(b'x')",
    "Password=B'x'",
    "PASSWORD=BYTEARRAY(B'x')",
    'token=b"x"',
    "--password='x'",
    "-password='x'",
    "run --password='x' --user bob",
    "x-auth-token='x'",
    "--x-auth-token='x'",
    '{"message": "Set \'password\': true", "status": "ok"}',
    "{'password': ['<'], 'status': 'ok'}",
    "[['token', ['<x']], ['status', 'ok']]",
]


@pytest.mark.parametrize("text", _WHOLE_TEXTS, ids=_variant_ids(len(_WHOLE_TEXTS)))
def test_text_redaction_replaces_the_whole_text(text: str) -> None:
    out = scrub_event({"extra": {"form": text}})
    assert out["extra"]["form"] == "[Filtered]"
    assert scrub_event(out) == out


def test_a_list_item_that_is_only_a_name_is_kept() -> None:
    out = scrub_event({"extra": {"other": ["x", "b'token'"], "one": "'token'"}})
    assert out["extra"] == {"other": ["x", "b'token'"], "one": "'token'"}


def test_a_dict_next_to_text_that_names_a_credential_keeps_its_siblings() -> None:
    event = {"extra": {"d": {"a": "keep", "b": "{'password': 'x'}", "c": ["keep", "keep2"]}}}
    out = scrub_event(event)
    assert out["extra"]["d"] == {"a": "keep", "b": "[Filtered]", "c": ["keep", "keep2"]}


class _Shown:
    def __init__(self, text: str) -> None:
        self.text = text

    def __repr__(self) -> str:
        return self.text


class _Holder:
    def __init__(self) -> None:
        self.user = "bob"
        self.password = TEXT_SECRET


def _wrap(value: Any, depth: int) -> Any:
    for _ in range(depth):
        value = {"w": value, "sib": "keep-me"}
    return value


def _leaves() -> Dict[str, Callable[[], Any]]:
    from collections import OrderedDict, defaultdict

    from django.http import QueryDict

    def querydict() -> Any:
        q = QueryDict(mutable=True)
        q.update({"password": TEXT_SECRET})
        return q

    return {
        "variant-a": lambda: OrderedDict([("password", TEXT_SECRET), ("k", "v")]),
        "variant-b": lambda: defaultdict(str, {"password": TEXT_SECRET}),
        "variant-c": querydict,
        "variant-d": lambda: {("password", TEXT_SECRET), ("k", "v")},
        "variant-e": lambda: _Shown("<Foo {'password': '%s'}>" % TEXT_SECRET),
        "variant-f": lambda: _Holder(),
        "variant-g": lambda: "{'password': '%s'}" % TEXT_SECRET,
        "variant-h": lambda: '{"password": "%s"}' % TEXT_SECRET,
        "variant-i": lambda: _Shown("Cred(user='bob', password='%s')" % TEXT_SECRET),
    }


def _capture_in_frame(value: Any) -> List[Dict[str, Any]]:
    import io
    from unittest.mock import patch

    from sentry_sdk.transport import Transport

    from observe_kit.sentry.config import init_sentry

    class _T(Transport):
        def __init__(self) -> None:
            super().__init__()
            self.events: List[Dict[str, Any]] = []

        def capture_envelope(self, envelope: Any) -> None:
            buffer = io.BytesIO()
            envelope.serialize_into(buffer)
            event = envelope.get_event()
            if event is not None:
                self.events.append(json.loads(json.dumps(event)))

    with patch("observe_kit.sentry.config.sentry_sdk.init") as mock_init:
        init_sentry(
            dsn="https://k@sentry.invalid/1", environment="test", include_local_variables=True
        )
    options = dict(mock_init.call_args[1])
    del options["integrations"]
    transport = _T()
    client = sentry_sdk.Client(**options, transport=transport, default_integrations=False)
    with sentry_sdk.isolation_scope(), sentry_sdk.new_scope() as scope:
        scope.set_client(client)
        try:
            local = value  # noqa: F841
            raise ValueError("x")
        except ValueError:
            sentry_sdk.capture_exception()
    return transport.events


@pytest.mark.parametrize("depth", [0, 2, 4, 5, 8])
@pytest.mark.parametrize("leaf", _leaves())
@pytest.mark.parametrize("place", ["slot", "free", "context", "breadcrumb", "body", "frame"])
def test_attached_text_through_the_sdk_variants(place: str, leaf: str, depth: int) -> None:
    value = _wrap(_leaves()[leaf](), depth)
    if place == "frame":
        events = _capture_in_frame(value)
    elif place == "body":

        def attach(scope: Any) -> None:
            def processor(event: Any, hint: Any) -> Any:
                event.setdefault("request", {})["data"] = value
                return event

            scope.add_event_processor(processor)

        events = _capture(attach)
    else:
        events = _capture(_attach(place, value))
    (sent,) = events
    assert TEXT_SECRET not in json.dumps(sent)


@pytest.mark.parametrize(
    "unit",
    [
        "'" * 4,
        "\\" * 4,
        "'password'" + " " * 64,
        "bytearray(b'",
        "password ",
        "\\'password\\'",
        "[{'a': <Foo ",
    ],
    ids=_variant_ids(7),
)
def test_text_scan_is_linear_for_hostile_text(unit: str) -> None:
    import time

    def best(size: int) -> float:
        text = unit * (size // len(unit))
        spans = []
        for _ in range(2):
            started = time.perf_counter()
            scrub_event({"extra": {"form": text}})
            spans.append(time.perf_counter() - started)
        return min(spans)

    assert best(400_000) < best(100_000) * 8
