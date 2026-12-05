from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any, Optional

from django.utils.deprecation import MiddlewareMixin

if TYPE_CHECKING:
    from django.http import HttpRequest, HttpResponse

from ..context import get_request_context
from ..paths import matcher_for_signal
from ..settings import get_observe_kit_settings
from .filters import get_log_extra

logger = logging.getLogger("observe_kit.request")


class RequestLoggingMiddleware(MiddlewareMixin):
    """Emit a canonical request_complete event after each response."""

    def __init__(self, get_response: Optional[Any] = None) -> None:
        super().__init__(get_response)
        self._exclude = matcher_for_signal(get_observe_kit_settings(), "logging")

    def process_response(self, request: "HttpRequest", response: "HttpResponse") -> "HttpResponse":
        if self._exclude and self._exclude.matches(request.path):
            return response
        try:
            context = get_request_context()
            extra = get_log_extra(
                "request_complete", status=context.status or getattr(response, "status_code", None)
            )
            logger.info("request_complete", extra={"extra": extra})
        except Exception as e:
            logger.warning(
                "Failed to log request completion", extra={"error": str(e)}, exc_info=True
            )
        return response
