from __future__ import annotations

import logging
from typing import Any, Dict

from ..conf import BODY_LOG_WARNING
from ..context import get_request_context
from ..log_sanitize import safe_extra

# Fields that should never be logged (may contain PII)
FORBIDDEN_LOG_FIELDS = {
    "body",
    "request_body",
    "response_body",
    "data",
    "payload",
    "content",
    "request_data",
    "response_data",
}

_TRACE_KEYS = ("trace_id", "span_id")


class RequestContextFilter(logging.Filter):
    """Inject request context fields into log records.

    Inside a request (``context.method`` is set) all context fields are added, nulls
    included. Outside one only ``trace_id`` and ``span_id`` are added, when set. A field
    already on the record is left alone.

    Note: Request and response bodies are never included in logs to prevent PII exposure.
    """

    def filter(self, record: logging.LogRecord) -> bool:  # noqa: A003
        context = get_request_context()
        fields = context.as_log_context()
        if context.method is None:
            # Not a request: keep only the trace correlation ids that are actually set.
            fields = {k: v for k, v in fields.items() if k in _TRACE_KEYS and v is not None}
        for key, value in fields.items():
            # The caller's own value wins (the middleware logs the response status).
            if key not in record.__dict__:
                setattr(record, key, value)
        return True


def get_log_extra(event: str, **fields: Any) -> Dict[str, Any]:
    """Get log extra fields: ``event`` plus the caller's fields.

    Request context fields are not included; ``RequestContextFilter`` adds them once.

    Automatically removes any fields that might contain request/response bodies
    to prevent PII exposure. Bodies are never logged. A name ``LogRecord``
    already uses gets a ``field_`` prefix, so the result is usable as ``extra``.

    Args:
        event: Event name
        **fields: Additional fields to include

    Returns:
        Dictionary of log fields with forbidden fields removed
    """
    payload = {"event": event}

    # Add user fields, but remove any that might contain bodies
    for key, value in fields.items():
        key_lower = key.lower()
        if any(forbidden in key_lower for forbidden in FORBIDDEN_LOG_FIELDS):
            # Silently omit body fields - don't log them at all
            continue
        payload[key] = value

    return safe_extra(payload)


def sanitize_log_data(data: Dict[str, Any]) -> Dict[str, Any]:
    """Remove potentially sensitive data from log dictionaries.

    Removes fields that might contain request/response bodies or other PII.

    Args:
        data: Dictionary to sanitize

    Returns:
        Sanitized dictionary with forbidden fields removed
    """
    sanitized = {}
    for key, value in data.items():
        key_lower = str(key).lower()
        if any(forbidden in key_lower for forbidden in FORBIDDEN_LOG_FIELDS):
            # Replace with warning message instead of omitting completely
            sanitized[key] = BODY_LOG_WARNING
        else:
            sanitized[key] = value
    return sanitized
