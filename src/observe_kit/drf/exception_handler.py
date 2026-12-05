from __future__ import annotations

import importlib.util
import logging
from typing import Optional

from django.http import HttpRequest
from rest_framework import status
from rest_framework.response import Response
from rest_framework.views import exception_handler

from ..logging import log_request_complete
from ..paths import matcher_for_signal
from ..settings import get_observe_kit_settings

logger = logging.getLogger(__name__)


def observed_exception_handler(exc: Exception, context: dict) -> Optional[Response]:
    """DRF exception handler that is PII-safe and Sentry-aware."""

    response = exception_handler(exc, context)
    request: Optional[HttpRequest] = context.get("request") if context else None
    if response is not None and response.status_code < 500:
        return response

    if response is None:
        response = Response(
            {"detail": "Server Error"}, status=status.HTTP_500_INTERNAL_SERVER_ERROR
        )

    if importlib.util.find_spec("sentry_sdk") is not None:
        import sentry_sdk

        sentry_sdk.capture_exception(exc)

    if request and not _log_excluded(request):
        log_request_complete(logger, exception=str(exc))
    return response


def _log_excluded(request: HttpRequest) -> bool:
    """True when the path is excluded from the request log (``EXCLUDE_PATHS[_LOGGING]``).

    Only runs on the 5xx path. An invalid config must not raise from an exception
    handler (``manage.py check`` reports it as E006), so it fails open and logs.
    """
    try:
        return matcher_for_signal(get_observe_kit_settings(), "logging").matches(request.path)
    except Exception:  # noqa: BLE001
        return False
