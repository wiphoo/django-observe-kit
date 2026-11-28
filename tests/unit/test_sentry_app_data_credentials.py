"""Credential names are redacted in the data an application attaches to Sentry.

Events go through the real SDK (scope APIs, serializer, ``EventScrubber``) into a
capturing transport.
"""

import copy
import json
from types import MappingProxyType
from typing import Any, Callable, Dict, List, Optional
from unittest.mock import patch

import pytest
import sentry_sdk
from django.test import override_settings
from sentry_sdk.envelope import Envelope
from sentry_sdk.transport import Transport

from observe_kit.conf import BODY_SECRET_KEYS
from observe_kit.pii_rules import PiiLevel
from observe_kit.sentry.config import init_sentry, scrub_event

Event = Dict[str, Any]
SECRET = "hunter2-RAW"
LEVELS = [PiiLevel.BASIC, PiiLevel.SENSITIVE]


class _CapturingTransport(Transport):
    def __init__(self) -> None:
        super().__init__()
        self.events: List[Event] = []

    def capture_envelope(self, envelope: Envelope) -> None:
        event = envelope.get_event()
        if event is not None:
            # What the HTTP transport would put on the wire; fails on cycles.
            self.events.append(json.loads(json.dumps(event, allow_nan=False)))


def _capture(
    attach: Callable[[Any], None],
    level: PiiLevel = PiiLevel.BASIC,
    before_send: Optional[Callable[..., Any]] = None,
    **message_kwargs: Any,
) -> List[Event]:
    with patch("observe_kit.sentry.config.sentry_sdk.init") as mock_init:
        init_sentry(
            dsn="https://k@sentry.invalid/1",
            environment="test",
            pii_level=level,
            before_send=before_send,
        )
    options = dict(mock_init.call_args[1])
    del options["integrations"]  # would patch Django globally
    transport = _CapturingTransport()
    client = sentry_sdk.Client(**options, transport=transport, default_integrations=False)
    with sentry_sdk.isolation_scope(), sentry_sdk.new_scope() as scope:
        scope.set_client(client)
        attach(scope)
        sentry_sdk.capture_message("hello", **message_kwargs)
    return transport.events


ATTACH: Dict[str, Callable[[Any], None]] = {
    "extra-nested": lambda s: s.set_extra("form", {"password": SECRET}),
    "extra-deeper-in-list": lambda s: s.set_extra("forms", [{"a": {"Token": SECRET}}]),
    "extra-pair-list": lambda s: s.set_extra("form", [["api_key", SECRET]]),
    "extra-tuple": lambda s: s.set_extra("form", ({"secret": SECRET},)),
    "extra-under-walk-key": lambda s: s.set_extra("value", {"password": SECRET}),
    "extra-container-value": lambda s: s.set_extra("form", {"password": [SECRET]}),
    "extra-access_token": lambda s: s.set_extra("access_token", SECRET),
    "extra-refresh_token": lambda s: s.set_extra("refresh_token", SECRET),
    "extra-signature": lambda s: s.set_extra("signature", SECRET),
    "context": lambda s: s.set_context("c", {"password": SECRET}),
    "context-nested": lambda s: s.set_context("c", {"d": {"passwd": SECRET}}),
    "tag": lambda s: s.set_tag("password", SECRET),
    "user": lambda s: s.set_user({"access_token": SECRET}),
    "user-nested": lambda s: s.set_user({"data": {"password": SECRET}}),
    "breadcrumb": lambda s: sentry_sdk.add_breadcrumb(data={"access_token": SECRET}),
    "breadcrumb-nested": lambda s: sentry_sdk.add_breadcrumb(data={"f": {"password": SECRET}}),
}


@pytest.mark.parametrize("level", LEVELS)
@pytest.mark.parametrize("name", ATTACH)
def test_attached_credentials_are_redacted(name: str, level: PiiLevel) -> None:
    (sent,) = _capture(ATTACH[name], level)

    assert SECRET not in json.dumps(sent)
    assert "[Filtered]" in json.dumps(sent)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"extras": {"f": {"password": SECRET}}},
        {"contexts": {"c": {"token": SECRET}}},
        {"tags": {"api_key": SECRET}},
        {"user": {"data": {"secret": SECRET}}},
    ],
)
def test_capture_message_data_is_redacted(kwargs: Dict[str, Any]) -> None:
    (sent,) = _capture(lambda s: None, **kwargs)

    assert SECRET not in json.dumps(sent)


def test_only_listed_names_are_redacted() -> None:
    kept = {name: f"keep-{name}" for name in ("code", "key", "session", "sig", "client_secret")}
    empty = {"password": "", "token": None}

    (sent,) = _capture(lambda s: s.set_extra("data", {**kept, "nothing": empty}))

    assert sent["extra"]["data"] == {**kept, "nothing": empty}
    assert not {"code", "key", "session", "sig"} & BODY_SECRET_KEYS


@pytest.mark.parametrize(
    "settings, expected",
    [({"EXTRA_MASK_FIELDS": ["password"]}, "hu***"), ({"EXTRA_DROP_HEADERS": ["password"]}, None)],
)
def test_operator_rules_win(settings: Dict[str, Any], expected: Optional[str]) -> None:
    with override_settings(OBSERVE_KIT=settings):
        (sent,) = _capture(lambda s: s.set_extra("form", {"password": SECRET}))

    assert sent["extra"]["form"].get("password") == expected


def test_none_level_sends_data_as_attached() -> None:
    (sent,) = _capture(ATTACH["extra-nested"], PiiLevel.NONE)

    assert sent["extra"]["form"] == {"password": SECRET}


def test_application_objects_are_not_mutated() -> None:
    form = {"password": SECRET, "rows": [{"token": SECRET}], "pair": ({"secret": SECRET},)}
    original = copy.deepcopy(form)

    def attach(scope: Any) -> None:
        scope.set_extra("form", form)
        scope.set_context("c", form)
        scope.set_user(dict(form))  # the SDK EventScrubber edits this dict in place
        sentry_sdk.add_breadcrumb(data=dict(form))  # and this one

    (sent,) = _capture(attach, before_send=lambda event, hint: {**event, "tags": form})
    scrub_event({"extra": {"form": form}, "contexts": {"c": form}, "user": form})

    assert form == original
    assert SECRET not in json.dumps(sent)


@pytest.mark.parametrize("level", LEVELS)
def test_credentials_added_by_user_hook_are_redacted(level: PiiLevel) -> None:
    form = {"password": SECRET}

    def hook(event: Event, hint: Dict[str, Any]) -> Event:
        event.setdefault("extra", {}).update({"password": SECRET, "form": form})
        event["contexts"] = {"c": {"token": SECRET}}
        event["user"] = {"access_token": SECRET}
        event["tags"] = [("password", SECRET)]
        event["breadcrumbs"] = {"values": [{"data": form}]}
        event["logentry"] = {"message": "m", "params": {"password": SECRET}}
        return event

    (sent,) = _capture(lambda s: None, level, before_send=hook)

    assert SECRET not in json.dumps(sent)
    assert sent["extra"]["password"] == "[Filtered]"
    assert form == {"password": SECRET}


def test_cycles_from_user_hook_are_cut() -> None:
    cycle: Dict[str, Any] = {"password": SECRET}
    cycle["self"] = cycle
    loop: List[Any] = [cycle]
    loop.append(loop)

    def hook(event: Event, hint: Dict[str, Any]) -> Event:
        event["extra"] = {"cycle": cycle, "loop": loop}
        return event

    (sent,) = _capture(lambda s: None, before_send=hook)

    assert SECRET not in json.dumps(sent)
    assert sent["extra"]["cycle"] == {"password": "[Filtered]", "self": "[Filtered]"}
    assert cycle["self"] is cycle and cycle["password"] == SECRET


def test_deep_data_from_user_hook_is_cut() -> None:
    deep: Dict[str, Any] = {"password": SECRET}
    for _ in range(5000):
        deep = {"next": deep}

    def hook(event: Event, hint: Dict[str, Any]) -> Event:
        event["extra"] = {"deep": deep}
        return event

    (sent,) = _capture(lambda s: None, before_send=hook)

    assert SECRET not in json.dumps(sent)
    assert "[Filtered]" in json.dumps(sent)


def test_widely_shared_data_from_user_hook_is_bounded() -> None:
    shared: List[Any] = ["x"]
    for _ in range(40):  # 2**40 paths
        shared = [shared, shared]

    def hook(event: Event, hint: Dict[str, Any]) -> Event:
        event["extra"] = {"shared": shared}
        return event

    (sent,) = _capture(lambda s: None, before_send=hook)

    assert "[Filtered]" in json.dumps(sent)


def test_mappings_and_unserializable_objects_from_user_hook() -> None:
    def hook(event: Event, hint: Dict[str, Any]) -> Event:
        event["extra"] = {"proxy": MappingProxyType({"password": SECRET}), "obj": object()}
        return event

    (sent,) = _capture(lambda s: None, before_send=hook)

    assert sent["extra"] == {"proxy": {"password": "[Filtered]"}, "obj": "[Filtered]"}


@pytest.mark.parametrize("failing", ["scrubber", "user-hook"])
def test_hooks_never_raise(failing: str) -> None:
    def boom(*args: Any) -> Any:
        raise RuntimeError(SECRET)

    with patch("observe_kit.sentry.config.sentry_sdk.init") as mock_init:
        init_sentry(
            dsn="https://k@sentry.invalid/1",
            environment="test",
            before_send=boom if failing == "user-hook" else None,
        )
    options = mock_init.call_args[1]
    with patch("observe_kit.sentry.config.scrub_event", side_effect=boom):
        assert options["before_send"]({}, {}) is None
        assert options["before_send_transaction"]({}, {}) is None


def test_span_data_and_frame_vars_are_redacted() -> None:
    event: Event = {
        "spans": [{"data": {"f": {"password": SECRET}}, "tags": {"token": SECRET}}],
        "exception": {
            "values": [{"stacktrace": {"frames": [{"vars": {"f": {"secret": SECRET}}}]}}]
        },
    }

    assert SECRET not in str(scrub_event(event))
