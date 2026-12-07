"""Sanitize what Sentry derives from application log records.

The SDK's logging integration reads the original ``LogRecord``, not the sanitized
output, so both things it builds are cleaned with :func:`sanitize_record`, found
through the ``log_record`` hint: breadcrumbs in ``before_breadcrumb``, and events in
an event processor. A processor runs before the SDK serializes the event (while
``extra`` still holds the objects), before the SDK's ``EventScrubber`` and before
``before_send``, so ``scrub_event`` still applies afterwards, to the user's
additions too.

Levels: the stricter of ``logs`` and ``sentry``. Free text (not dict keys) is left
unhashed when ``sentry`` is ``SENSITIVE``, because ``scrub_event`` scrubs it again at
that level and a hash inside a URL cannot be recognised on a second pass.

Objects are shown no more openly than the SDK would show them: see
:mod:`.log_objects`.

If an SDK internal that :mod:`.log_objects` relies on is missing or changed, both
still deliver, with the log data replaced by a placeholder, and warn once.

Neither hook may raise: the SDK then keeps the raw breadcrumb or event (and
``sentry-sdk`` 2.66 lets a ``before_breadcrumb`` error reach the logging call).
"""

from __future__ import annotations

import logging
from functools import partial
from typing import Any, Dict, Optional, Tuple

import sentry_sdk
from sentry_sdk import serializer
from sentry_sdk.integrations import Integration
from sentry_sdk.integrations.logging import ignore_logger
from sentry_sdk.scope import add_global_event_processor

from ..conf import BODY_REDACTED, PII_SINK_LOGS
from ..log_sanitize import (
    LOG_RECORD_CORE_FIELDS,
    reduce_request_extra,
    sanitize_record,
    sanitize_template_and_args,
)
from ..pii_rules import PiiLevel, get_pii_config, marked_digests
from .log_objects import SentryScrubber, breadcrumb_levels, event_levels, sdk_drift

_STRICTNESS = (PiiLevel.NONE, PiiLevel.BASIC, PiiLevel.SENSITIVE)
_WITHHELD = f"{BODY_REDACTED} observe_kit: log data withheld, unsupported sentry-sdk"
_DRIFT_LOGGER = logging.getLogger("observe_kit.sentry.sdk_drift")
ignore_logger(_DRIFT_LOGGER.name)  # the warning must not go through Sentry itself
_drift_warned = False


def _sdk_drifted() -> bool:
    """True if log data cannot be cleaned with this SDK. Warns the first time."""
    global _drift_warned
    name = sdk_drift()
    if name is None:
        return False
    if not _drift_warned:
        _drift_warned = True  # before logging: nothing the warning reaches warns again
        _DRIFT_LOGGER.warning(
            "observe_kit: sentry-sdk %s is not supported (internal %r is missing or changed); "
            "log data is withheld from Sentry events and breadcrumbs",
            getattr(sentry_sdk, "VERSION", "?"),
            name,
        )
    return True


class LogRecordIntegration(Integration):
    """Registers the cleaning of log-created events for the client it is set up on."""

    identifier = "observe_kit_log_records"

    def __init__(self, sentry_level: PiiLevel) -> None:
        self.sentry_level = sentry_level

    @staticmethod
    def setup_once() -> None:
        add_global_event_processor(_process_event)

    def _sanitize(
        self, record: logging.LogRecord, sdk_levels: int
    ) -> Tuple[logging.LogRecord, PiiLevel, PiiLevel]:
        level = max(
            get_pii_config().get_level(PII_SINK_LOGS), self.sentry_level, key=_STRICTNESS.index
        )
        text_level = PiiLevel.BASIC if self.sentry_level == PiiLevel.SENSITIVE else level
        # Sentry takes the exception from ``exc_info`` itself: don't format it here.
        with marked_digests():  # ``scrub_event`` sees these values again
            clean = sanitize_record(
                record,
                format_exception=lambda _: "",
                level=level,
                text_level=text_level,
                scrubber_class=partial(SentryScrubber, sdk_levels=sdk_levels),
            )
        return clean, level, text_level

    def before_breadcrumb(
        self, crumb: Dict[str, Any], hint: Dict[str, Any]
    ) -> Optional[Dict[str, Any]]:
        try:
            record = hint.get("log_record")
            if record is None:
                return crumb
            if _sdk_drifted():
                kept = ("type", "level", "category", "timestamp")
                return {**{k: crumb[k] for k in kept if k in crumb}, "message": _WITHHELD}
            clean = self._sanitize(record, breadcrumb_levels())[0]
            # Only the entries the SDK would send, chosen before any is dropped.
            sent = list(crumb.get("data", ()))[: serializer.MAX_DATABAG_BREADTH]
            return {
                **crumb,
                "message": clean.getMessage(),
                "data": {k: clean.__dict__[k] for k in sent if k in clean.__dict__},
            }
        except BaseException:  # noqa: BLE001 - drop the breadcrumb, never keep it raw
            return None

    def clean_event(self, event: Dict[str, Any], record: logging.LogRecord) -> None:
        if _sdk_drifted():
            # All of ``extra``: without the SDK's limits, dropping only the record's
            # entries could move ones it would have cut off into view.
            event.pop("extra", None)
            event.pop("message", None)
            event["logentry"] = {"message": _WITHHELD, "formatted": _WITHHELD}
            return
        clean, level, text_level = self._sanitize(record, event_levels())
        extra = event.get("extra")
        if isinstance(extra, dict):
            # The SDK sends the first entries only: cut before a rule drops one.
            for key in list(extra)[serializer.MAX_DATABAG_BREADTH :]:
                del extra[key]
            for key in list(extra):
                if key in record.__dict__ and key not in LOG_RECORD_CORE_FIELDS:
                    if key in clean.__dict__:
                        extra[key] = clean.__dict__[key]
                    else:
                        del extra[key]
        logentry = event.get("logentry")
        if isinstance(logentry, dict):
            template, args = sanitize_template_and_args(
                record, clean, logentry.get("message"), level, text_level
            )
            cleaned = {"message": template, "formatted": clean.getMessage()}
            if args is not None:
                cleaned["params"] = args
            event["logentry"] = cleaned


def _process_event(event: Any, hint: Any) -> Any:
    try:
        record = hint.get("log_record")
        if record is None:
            return event
        integration = sentry_sdk.get_client().get_integration(LogRecordIntegration)
        if integration is not None:
            integration.clean_event(event, record)
        return event
    except BaseException:  # noqa: BLE001 - drop the event, never send it raw
        return None


class RequestExtraIntegration(Integration):
    """At Sentry ``NONE``: only reduce a request to ``<METHOD path>``.

    The SDK would otherwise send the request repr, which includes the query string,
    in event ``extra``, breadcrumb ``data`` and, for a request passed as a log argument,
    the formatted message and params. Nothing else is scrubbed here.
    """

    identifier = "observe_kit_request_extra"

    @staticmethod
    def setup_once() -> None:
        add_global_event_processor(_reduce_event_request)

    @staticmethod
    def before_breadcrumb(crumb: Dict[str, Any], hint: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        try:
            record = hint.get("log_record")
            _reduce_in(crumb.get("data"), record)
            if record is not None and (clean := reduce_request_extra(record)) is not record:
                if clean.args is not record.args:
                    crumb["message"] = clean.getMessage()
        except Exception:  # noqa: BLE001 - never raise; the crumb is kept unchanged
            pass
        return crumb


def _reduce_in(target: Any, record: Optional[logging.LogRecord]) -> None:
    if record is not None and isinstance(target, dict) and "request" in target:
        target["request"] = reduce_request_extra(record).__dict__.get("request", target["request"])


def _reduce_event_request(event: Any, hint: Any) -> Any:
    try:
        if sentry_sdk.get_client().get_integration(RequestExtraIntegration) is not None:
            record = hint.get("log_record")
            _reduce_in(event.get("extra"), record)
            logentry = event.get("logentry")
            if record is not None and isinstance(logentry, dict):
                clean = reduce_request_extra(record)
                if clean.args is not record.args:
                    logentry["formatted"] = clean.getMessage()
                    logentry["params"] = clean.args
    except Exception:  # noqa: BLE001 - never raise; the event is kept unchanged
        pass
    return event
