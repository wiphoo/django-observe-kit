"""Application log records must be sanitized on every output this library configures."""

from __future__ import annotations

import copy
import dataclasses
import hashlib
import io
import json
import logging
import re
import time
from collections import namedtuple
from collections.abc import Iterator
from importlib.metadata import version
from typing import Any
from unittest.mock import patch

import pytest
from django.http import QueryDict
from opentelemetry.sdk._logs import LoggerProvider
from opentelemetry.sdk._logs.export import InMemoryLogRecordExporter, SimpleLogRecordProcessor

from observe_kit.logging.config import RequestFormatter, configure_logging
from observe_kit.otel.config import _ensure_otel_logging_handler, _SafeOTelLogHandler
from observe_kit.pii_rules import PiiConfig, get_pii_config, set_pii_config


def _major_minor(release: str) -> tuple[int, int]:
    """``(major, minor)`` of a release string; tolerant of ``4.0rc1`` or ``3.3.0.dev1``."""
    match = re.match(r"(\d+)(?:\.(\d+))?", release)
    return (int(match.group(1)), int(match.group(2) or 0)) if match else (0, 0)


# ``exc_info_as_array`` first behaves as tested in python-json-logger 3.3.0.
_JSON_LOGGER_HAS_EXC_AS_ARRAY = _major_minor(version("python-json-logger")) >= (3, 3)

EMAIL = "alice@example.com"
SECRET = "s3cr3t-value"
PHONE = "0812345678"
LEAKS = (EMAIL, SECRET, PHONE)
_APP_LOGGERS = "app."  # loggers the tests log through; anything else is a stray
_TEST_LOGGER = "app.test_log_sanitization"


class Outputs:
    """The two outputs the library configures: JSON console and OTel log export."""

    def __init__(self, stream: io.StringIO, exporter: InMemoryLogRecordExporter) -> None:
        self.stream = stream
        self.exporter = exporter

    def json_lines(self) -> list[dict[str, Any]]:
        # Root-logger lines from other threads (late exporter or SDK logging) can land in the
        # outputs while a test runs; keep what the test itself logged.
        lines = [json.loads(line) for line in self.stream.getvalue().splitlines()]
        return [line for line in lines if str(line.get("logger")).startswith(_APP_LOGGERS)]

    def lines(self, count: int) -> list[dict[str, Any]]:
        """Exactly ``count`` test lines; on a mismatch the failure shows the raw stream."""
        found = self.json_lines()
        assert len(found) == count, f"expected {count} lines: {self.stream.getvalue()[:1000]}"
        return found

    def otel_records(self) -> list[Any]:
        finished = self.exporter.get_finished_logs()
        return [
            i.log_record for i in finished if i.instrumentation_scope.name.startswith(_APP_LOGGERS)
        ]

    def texts(self) -> dict[str, str]:
        otel = " ".join(f"{r.body!r} {dict(r.attributes)!r}" for r in self.otel_records())
        return {"console": self.stream.getvalue(), "otel": otel}

    def assert_clean(self, *leaks: str) -> None:
        for name, text in self.texts().items():
            assert text, f"nothing reached {name}"
            for leak in leaks or LEAKS:
                assert leak not in text, f"{leak!r} leaked to {name}: {text}"


@pytest.fixture
def outputs() -> Iterator[Outputs]:
    root = logging.getLogger()
    handlers, level = list(root.handlers), root.level
    original = get_pii_config()
    set_pii_config(PiiConfig())
    root.handlers = []
    configure_logging(level="INFO")
    stream = io.StringIO()
    root.handlers[0].setStream(stream)  # type: ignore[attr-defined]
    exporter = InMemoryLogRecordExporter()
    provider = LoggerProvider()
    provider.add_log_record_processor(SimpleLogRecordProcessor(exporter))
    _ensure_otel_logging_handler(provider)
    yield Outputs(stream, exporter)
    root.handlers, root.level = handlers, level
    set_pii_config(original)


@pytest.fixture
def log() -> logging.Logger:
    return logging.getLogger(_TEST_LOGGER)


def test_extra_fields_get_credential_redaction_and_field_rules(
    outputs: Outputs, log: logging.Logger
) -> None:
    extra = {
        "email": EMAIL,
        "phone": PHONE,
        "password": SECRET,
        "ctx": {"API_KEY": SECRET, "form": [("token", SECRET)], "note": f"mail {EMAIL}"},
        "authorization": f"Bearer {SECRET}",
        "_private": {"secret": SECRET},
        "count": 3,
    }
    original = copy.deepcopy(extra)

    log.info("hello", extra=extra)

    outputs.assert_clean()
    (line,) = outputs.lines(1)
    assert line["password"] == "[Filtered]"
    assert line["email"] == "a***@example.com"
    assert line["count"] == 3
    assert "authorization" not in line
    assert line["message"] == "hello"
    assert line["logger"] == "app.test_log_sanitization"
    assert extra == original


def test_log_request_complete_shape_flat_extra(outputs: Outputs, log: logging.Logger) -> None:
    log.info("request_complete", extra={"event": "request_complete", "token": SECRET})
    outputs.assert_clean()
    assert outputs.json_lines()[0]["token"] == "[Filtered]"


@pytest.mark.parametrize(
    "msg,args",
    [
        (f"login {EMAIL} https://h/cb?token={SECRET}&page=2", ()),
        ("login %s %s", (EMAIL, f"https://h/cb?password={SECRET}")),
        ("GET /cb?access_token=%s from %s", (SECRET, EMAIL)),
        ("%(who)s sent %(password)s", ({"who": EMAIL, "password": SECRET},)),
        ("payload %s", ({"password": SECRET, "email": EMAIL},)),
        ("payloads %s %d", ([{"api_key": SECRET}], 3)),
    ],
)
def test_message_and_args(
    outputs: Outputs, log: logging.Logger, msg: str, args: tuple[Any, ...]
) -> None:
    snapshot = copy.deepcopy(args)
    log.info(msg, *args)
    outputs.assert_clean()
    assert args == snapshot


def test_args_formatting_is_preserved(outputs: Outputs, log: logging.Logger) -> None:
    log.info("%s took %.2f s (%d%%) %r", "job", 1.5, 90, None)
    assert outputs.json_lines()[0]["message"] == "job took 1.50 s (90%) None"
    assert outputs.otel_records()[0].body == "job took 1.50 s (90%) None"


def test_dict_message(outputs: Outputs, log: logging.Logger) -> None:
    msg = {"password": SECRET, "user": EMAIL}
    log.info(msg)
    outputs.assert_clean()
    assert msg == {"password": SECRET, "user": EMAIL}
    assert outputs.json_lines()[0]["password"] == "[Filtered]"


def test_exception_text_and_stack_info(outputs: Outputs, log: logging.Logger) -> None:
    try:
        raise ValueError(f"bad {EMAIL} at https://h/?token={SECRET}")
    except ValueError as exc:
        log.exception("boom %s", exc, stack_info=True)
    outputs.assert_clean(EMAIL, SECRET)
    (line,) = outputs.lines(1)
    assert "ValueError: bad a***@example.com" in line["exc_info"]
    assert line["stack_info"].startswith("Stack (most recent call last)")
    attributes = outputs.otel_records()[0].attributes
    assert attributes["exception.type"] == "ValueError"
    assert "a***@example.com" in attributes["exception.message"]
    assert "Traceback" in attributes["exception.stacktrace"]


def test_cached_exc_text_from_an_earlier_formatter_is_sanitized(outputs: Outputs) -> None:
    # A real logger always sets ``name``; ``makeLogRecord`` leaves it ``None``, which breaks
    # the process-wide ``callHandlers`` patch left by any earlier real ``sentry_sdk.init()``.
    record = logging.makeLogRecord(
        {
            "name": "app.test_log_sanitization",
            "msg": "boom",
            "levelno": logging.ERROR,
            "exc_text": f"ValueError: {EMAIL}",
        }
    )
    record.message = f"stale {EMAIL}"
    logging.getLogger().handle(record)
    outputs.assert_clean(EMAIL)


def test_objects_are_sanitized(outputs: Outputs, log: logging.Logger) -> None:
    @dataclasses.dataclass
    class Login:
        user: str
        password: str

    Row = namedtuple("Row", "user password")

    class Request:
        def __repr__(self) -> str:
            return f"<WSGIRequest: GET '/cb?token={SECRET}&email={EMAIL}'>"

    log.warning(
        "objects",
        extra={
            "login": Login(EMAIL, SECRET),
            "row": Row(EMAIL, SECRET),
            "request": Request(),
            "err": ValueError(EMAIL),
            "raw": f"to {EMAIL}".encode(),
            "tags": {EMAIL},
        },
    )
    log.error(ValueError(EMAIL))
    outputs.assert_clean()


def test_original_record_is_untouched_for_other_handlers(
    outputs: Outputs, log: logging.Logger
) -> None:
    seen: list[logging.LogRecord] = []

    class Collect(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            seen.append(record)

    logging.getLogger().addHandler(Collect())
    payload = {"token": SECRET}
    log.info("to %s", EMAIL, extra={"password": SECRET, "payload": payload})

    (record,) = seen
    assert record.msg == "to %s"
    assert record.args == (EMAIL,)
    assert record.password == SECRET  # type: ignore[attr-defined]
    assert record.payload is payload  # type: ignore[attr-defined]
    outputs.assert_clean()


def test_hash_is_applied_once_on_every_output(
    outputs: Outputs, log: logging.Logger, observe_kit_settings: Any
) -> None:
    set_pii_config(PiiConfig(levels={"logs": "SENSITIVE"}))
    expected = hashlib.sha256(b"salt10.0.0.1").hexdigest()
    with observe_kit_settings({"PII_HASH_SALT": "salt"}):
        log.info("x", extra={"ip": "10.0.0.1"})
    assert outputs.json_lines()[0]["ip"] == expected
    assert outputs.otel_records()[0].attributes["ip"] == expected


def test_operator_rules_win(
    outputs: Outputs, log: logging.Logger, observe_kit_settings: Any
) -> None:
    with observe_kit_settings({"EXTRA_DROP_HEADERS": ["token"], "EXTRA_MASK_FIELDS": ["password"]}):
        log.info("x", extra={"token": SECRET, "password": SECRET})
    (line,) = outputs.lines(1)
    assert "token" not in line
    assert line["password"] == "s3***"


def test_inactive_hash_rule_does_not_disable_credential_redaction(
    outputs: Outputs, log: logging.Logger, observe_kit_settings: Any
) -> None:
    # Hash rules are only active at SENSITIVE; at BASIC the default redaction applies.
    with observe_kit_settings({"EXTRA_HASH_FIELDS": ["password", "token"]}):
        log.info("%(password)s https://h/cb?token=%(password)s", {"password": SECRET})
        log.info(
            "x",
            extra={"password": SECRET, "nested": {"token": SECRET}, "form": [["password", SECRET]]},
        )
    outputs.assert_clean()
    line = outputs.json_lines()[1]
    assert line["password"] == line["nested"]["token"] == "[Filtered]"
    assert line["form"] == [["password", "[Filtered]"]]


def test_none_level_leaves_records_as_given(outputs: Outputs, log: logging.Logger) -> None:
    set_pii_config(PiiConfig(levels={"logs": "NONE"}))
    log.info("to %s", EMAIL, extra={"password": SECRET})
    for text in outputs.texts().values():
        assert EMAIL in text and SECRET in text


@pytest.mark.parametrize("target", ["sanitize_body", "_scrub_text"])
def test_sanitizer_failure_never_emits_raw_and_never_raises(
    outputs: Outputs, log: logging.Logger, target: str, capsys: pytest.CaptureFixture[str]
) -> None:
    with patch(f"observe_kit.log_sanitize.{target}", side_effect=RuntimeError(SECRET)):
        log.info("to %s?x", EMAIL, extra={"password": SECRET})
    outputs.assert_clean()
    assert "[Filtered]" in outputs.json_lines()[0]["message"]
    assert outputs.json_lines()[0]["logger"] == "app.test_log_sanitization"
    captured = capsys.readouterr()
    assert EMAIL not in captured.err and SECRET not in captured.err


def test_bad_format_args_do_not_dump_raw_values(
    outputs: Outputs, capsys: pytest.CaptureFixture[str]
) -> None:
    # Handed to the library's handlers directly: pytest's capture handlers would
    # report the bad format themselves.
    record = logging.makeLogRecord(
        {
            "name": "app.bad",
            "levelname": "INFO",
            "levelno": 20,
            "msg": "%d " + EMAIL,
            "args": (SECRET,),
        }
    )
    handlers = [
        h
        for h in logging.getLogger().handlers
        if isinstance(h, _SafeOTelLogHandler) or isinstance(h.formatter, RequestFormatter)
    ]
    assert len(handlers) == 2
    for handler in handlers:
        handler.handle(record)
    outputs.assert_clean()
    captured = capsys.readouterr()
    assert EMAIL not in captured.err and SECRET not in captured.err


def test_serialization_failure_does_not_dump_raw_values(
    outputs: Outputs, log: logging.Logger, capsys: pytest.CaptureFixture[str]
) -> None:
    formatter = logging.getLogger().handlers[0].formatter
    assert formatter is not None
    real = formatter.serialize_log_record  # type: ignore[attr-defined]
    calls: list[int] = []

    def flaky(data: Any) -> str:
        calls.append(1)
        if len(calls) == 1:
            raise TypeError("nope")
        return str(real(data))

    with patch.object(formatter, "serialize_log_record", side_effect=flaky):
        log.info("to %s", EMAIL)
    outputs.assert_clean()
    assert EMAIL not in capsys.readouterr().err


def test_hostile_values_do_not_raise_or_recurse(outputs: Outputs, log: logging.Logger) -> None:

    class Broken:
        def __str__(self) -> str:
            raise RuntimeError(SECRET)

        __repr__ = __str__

    class Chatty:
        def __str__(self) -> str:
            # In ``extra``, so only the sanitizer renders it.
            log.info("rendering", extra={"obj": Chatty()})
            return EMAIL

        __repr__ = __str__

    cycle: dict[str, Any] = {"password": SECRET}
    cycle["a"] = cycle
    cycle["b"] = [cycle, cycle]

    log.info("broken", extra={"obj": Broken(), "cycle": cycle, "keys": {(1, 2): EMAIL}})
    log.info("chatty", extra={"obj": Chatty()})
    outputs.assert_clean()
    messages = [line["message"] for line in outputs.json_lines()]
    assert "broken" in messages and "chatty" in messages
    assert len(messages) < 20


@pytest.mark.parametrize("chunk", [f"{EMAIL} ", "word ", "https://h/p?token=x ", "a?b ", "%40"])
def test_large_message_stays_fast(outputs: Outputs, log: logging.Logger, chunk: str) -> None:
    message = chunk * (200_000 // len(chunk))
    started = time.perf_counter()
    log.info(message, extra={"blob": message})
    # Four 200 KB scrubs (message and extra, two outputs). A quadratic pass takes minutes.
    assert time.perf_counter() - started < 20.0
    assert EMAIL not in outputs.stream.getvalue()


@pytest.mark.skipif(
    not _JSON_LOGGER_HAS_EXC_AS_ARRAY, reason="exc_info_as_array needs python-json-logger>=3.3"
)
def test_exception_as_array_formatter_option(outputs: Outputs, log: logging.Logger) -> None:
    formatter = logging.getLogger().handlers[0].formatter
    with patch.object(formatter, "exc_info_as_array", True, create=True):
        try:
            raise ValueError(f"bad {EMAIL}")
        except ValueError:
            log.exception("boom")
    outputs.assert_clean(EMAIL)
    assert isinstance(outputs.json_lines()[0]["exc_info"], list)


def _too_deep() -> Any:
    node: Any = {"password": SECRET}
    for _ in range(80):
        node = [node]
    return node


@pytest.mark.parametrize(
    "arg",
    [
        # ``.items()`` shows only the last value; the repr shows all of them.
        QueryDict(f"password={SECRET}&password="),
        [QueryDict(f"password={SECRET}&password=")],
        _too_deep(),
    ],
    ids=["querydict", "nested-querydict", "beyond-depth-cap"],
)
def test_arg_with_values_the_sanitizer_cannot_see_is_not_passed_through(
    outputs: Outputs, log: logging.Logger, arg: Any
) -> None:
    log.info("data %s", arg)
    outputs.assert_clean(SECRET)


def test_repeated_and_many_converted_objects_are_not_mistaken_for_cycles(
    outputs: Outputs, log: logging.Logger
) -> None:
    @dataclasses.dataclass
    class Item:
        n: int

    Row = namedtuple("Row", "n")
    item, row = Item(1), Row(2)

    log.info("x", extra={"repeated": [item, item, row, row]})
    log.info("x", extra={"many": [Item(n) for n in range(80)] + [Row(n) for n in range(80)]})

    repeated, many = outputs.lines(2)
    assert repeated["repeated"] == [{"n": 1}, {"n": 1}, {"n": 2}, {"n": 2}]
    assert many["many"] == [{"n": n} for n in range(80)] * 2


def test_cycle_through_converted_objects_terminates(outputs: Outputs, log: logging.Logger) -> None:
    @dataclasses.dataclass
    class Node:
        password: str
        child: Any = None

    node = Node(SECRET)
    node.child = node
    log.info("x", extra={"node": node})
    outputs.assert_clean(SECRET)
    assert outputs.json_lines()[0]["node"] == {"password": "[Filtered]", "child": "[Filtered]"}


def test_querydict_extra_and_msg(outputs: Outputs, log: logging.Logger) -> None:
    query = QueryDict(f"password={SECRET}&email={EMAIL}&n=1")
    log.info("post", extra={"post": query})
    log.info(query)
    outputs.assert_clean()
    first, second = outputs.lines(2)
    expected = {"password": "[Filtered]", "email": "a***@example.com", "n": "1"}
    assert first["post"] == expected
    assert {k: second[k] for k in expected} == expected


def _request_extra_cases() -> list[Any]:
    from django.test import AsyncRequestFactory, RequestFactory
    from rest_framework.request import Request

    query = {"token": "SENTINEL", "q": "plain"}
    wsgi = RequestFactory().get("/missing/", query)
    return [
        pytest.param(wsgi, "<GET /missing/>", id="wsgi"),
        pytest.param(AsyncRequestFactory().get("/missing/", query), "<GET /missing/>", id="asgi"),
        pytest.param(Request(wsgi), "<GET /missing/>", id="drf"),
        pytest.param(
            RequestFactory().post("/missing/?q=plain", {"a": "b"}), "<POST /missing/>", id="post"
        ),
    ]


@pytest.mark.parametrize("level", ["BASIC", "NONE"])
@pytest.mark.parametrize(("request_obj", "label"), _request_extra_cases())
def test_request_extra_is_method_and_path_only(
    outputs: Outputs, log: logging.Logger, request_obj: Any, label: str, level: str
) -> None:
    set_pii_config(PiiConfig(levels={"logs": level}))
    log.warning("Not Found: %s", "/missing/", extra={"request": request_obj, "status_code": 404})
    assert outputs.lines(1)[0]["request"] == label
    attrs = [dict(r.attributes) for r in outputs.otel_records()]
    assert attrs
    assert all(a["request"] == label for a in attrs)
    for text in outputs.texts().values():
        assert "?" not in text
        assert "SENTINEL" not in text
        assert "plain" not in text


@pytest.mark.parametrize("value", ["plain-string", {"a": 1}])
def test_non_request_request_extra_is_untouched(
    outputs: Outputs, log: logging.Logger, value: Any
) -> None:
    log.info("hi", extra={"request": value})
    assert outputs.lines(1)[0]["request"] == value


def test_request_path_email_is_still_masked(outputs: Outputs, log: logging.Logger) -> None:
    from django.test import RequestFactory

    log.warning("x", extra={"request": RequestFactory().get(f"/u/{EMAIL}/")})
    outputs.assert_clean(EMAIL)


@pytest.mark.parametrize(
    ("release", "expected"),
    [
        ("3.0.0", (3, 0)),
        ("3.3.0", (3, 3)),
        ("4.2.0", (4, 2)),
        ("4.0rc1", (4, 0)),
        ("3.3.0.dev1", (3, 3)),
        ("5", (5, 0)),
        ("weird", (0, 0)),
    ],
)
def test_major_minor_parses_release_strings(release: str, expected: tuple[int, int]) -> None:
    assert _major_minor(release) == expected


class _Hostile:
    """Looks like nothing; every attribute access fails."""

    def __getattr__(self, name: str) -> Any:
        raise RuntimeError(name)


def _bare_record(**extra: Any) -> logging.LogRecord:
    record = logging.LogRecord("n", 20, "p", 1, "m", None, None)
    record.__dict__.update(extra)
    return record


def test_reduce_request_extra_never_raises_on_hostile_attribute_access() -> None:
    from observe_kit.log_sanitize import reduce_request_extra

    record = _bare_record(request=_Hostile())
    assert reduce_request_extra(record) is record


def test_reduce_request_extra_accepts_a_lazy_object() -> None:
    from django.test import RequestFactory
    from django.utils.functional import SimpleLazyObject

    from observe_kit.log_sanitize import reduce_request_extra

    lazy = SimpleLazyObject(lambda: RequestFactory().get("/x?token=SENTINEL"))
    assert reduce_request_extra(_bare_record(request=lazy)).__dict__["request"] == "<GET /x>"


def test_reduce_request_extra_falls_back_to_a_placeholder() -> None:
    from django.http import HttpRequest

    from observe_kit.log_sanitize import reduce_request_extra

    class Broken(HttpRequest):
        def __getattribute__(self, name: str) -> Any:
            if name == "path":
                raise RuntimeError("boom")
            return super().__getattribute__(name)

    assert reduce_request_extra(_bare_record(request=Broken())).__dict__["request"] == "<request>"


def test_reduce_request_extra_leaves_exc_info_and_original_record_alone() -> None:
    import sys

    from django.test import RequestFactory

    from observe_kit.log_sanitize import reduce_request_extra

    try:
        raise ValueError("x")
    except ValueError:
        exc_info = sys.exc_info()
    request = RequestFactory().get("/x?a=b")
    record = _bare_record(request=request)
    record.exc_info = exc_info
    clean = reduce_request_extra(record)
    assert clean.exc_info == exc_info
    assert record.__dict__["request"] is request


def _assert_no_query(text: str) -> None:
    assert "<GET /p/>" in text
    for leak in ("?", "q=1", "token", "SENTINEL"):
        assert leak not in text


@pytest.mark.parametrize("level", ["BASIC", "SENSITIVE", "NONE"])
@pytest.mark.parametrize("mapping", [False, True], ids=["tuple", "mapping"])
@pytest.mark.parametrize("drf", [False, True], ids=["django", "drf"])
def test_request_log_argument_is_method_and_path_only(
    outputs: Outputs, log: logging.Logger, level: str, mapping: bool, drf: bool
) -> None:
    from django.test import RequestFactory
    from rest_framework.request import Request

    wsgi = RequestFactory().get("/p/", {"q": "1", "token": "SENTINEL"})
    request = Request(wsgi) if drf else wsgi
    set_pii_config(PiiConfig(levels={"logs": level}))
    if mapping:
        log.error("hit %(r)s now", {"r": request, "n": 7})
    else:
        log.error("hit %s then %s %d", request, "ok", 3)
    line = outputs.lines(1)[0]
    _assert_no_query(line["message"])
    assert ("now" in line["message"]) if mapping else ("then ok 3" in line["message"])
    for text in outputs.texts().values():
        _assert_no_query(text)


def test_request_log_argument_leaves_others_untouched() -> None:
    from django.test import RequestFactory

    from observe_kit.log_sanitize import reduce_request_extra

    class Lookalike:
        method, path = "GET", "/x?a=b"

        def __str__(self) -> str:
            return "lookalike"

    request = RequestFactory().get("/p/?q=1")
    args = (request, "s", 4, Lookalike())
    shared = logging.LogRecord("n", 20, "p", 1, "%s %s %s %s", args, None)
    clean = reduce_request_extra(shared)
    assert clean is not shared
    assert clean.args[:3] == ("<GET /p/>", "s", 4)
    assert clean.args[3] is args[3]
    assert shared.args is args and args[0] is request  # the caller's objects are not touched
    assert request.GET["q"] == "1"
    plain = logging.LogRecord("n", 20, "p", 1, "%s %s", ("a", 1), None)
    assert reduce_request_extra(plain) is plain
    for empty in (None, (), {}):
        bare = _bare_record()
        bare.args = empty
        assert reduce_request_extra(bare) is bare


def test_request_log_argument_other_handlers_still_see_the_original() -> None:
    from django.test import RequestFactory

    from observe_kit.log_sanitize import reduce_request_extra

    request = RequestFactory().get("/p/?q=1")
    mapping = {"r": request}
    record = logging.LogRecord("n", 20, "p", 1, "%(r)s", (mapping,), None)
    clean = reduce_request_extra(record)
    assert clean.getMessage() == "<GET /p/>"
    assert record.args is mapping and mapping["r"] is request
    assert "q=1" in record.getMessage()


def test_request_log_argument_reducer_failure_leaves_the_record(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from django.test import RequestFactory

    from observe_kit import log_sanitize

    request = RequestFactory().get("/p/?q=1")
    record = logging.LogRecord("n", 20, "p", 1, "%s", (request,), None)

    def boom(*_: Any, **__: Any) -> Any:
        raise RuntimeError("boom")

    monkeypatch.setattr(log_sanitize, "_request_label", boom)
    assert log_sanitize.reduce_request_extra(record) is record
    assert record.args == (request,)
