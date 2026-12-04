from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any, Callable

from asgiref.sync import iscoroutinefunction
from django.utils.deprecation import MiddlewareMixin

if TYPE_CHECKING:
    from django.http import HttpRequest, HttpResponse

from ..context import get_request_context
from ..paths import matcher_for_signal
from ..settings import get_observe_kit_settings
from .prometheus import get_in_progress_gauge, observe_request

logger = logging.getLogger(__name__)

_IN_PROGRESS_FLAG = "_observe_kit_in_progress"


class PrometheusRequestMiddleware(MiddlewareMixin):
    """Record per-request HTTP and DB metrics and the in-flight requests gauge."""

    def __init__(self, get_response: Callable[..., Any]) -> None:
        super().__init__(get_response)
        self._gauge = (
            get_in_progress_gauge() if get_observe_kit_settings().metrics_in_progress else None
        )
        self._exclude = matcher_for_signal(get_observe_kit_settings(), "metrics")

    def __call__(self, request: "HttpRequest") -> Any:
        if iscoroutinefunction(self):  # Django 4.2 has no ``async_mode``
            return super().__call__(request)  # coroutine; __acall__ owns the release
        try:
            return super().__call__(request)
        finally:
            self._release(request)

    async def __acall__(self, request: "HttpRequest") -> Any:
        # Single release point: also covers CancelledError (ASGI client disconnect) and
        # other BaseExceptions, which skip process_response. Known gap: a cancellation
        # landing while inc() runs in Django's sync_to_async worker thread finds no flag
        # here, so the gauge can stay one too high until the worker restarts.
        try:
            return await super().__acall__(request)
        finally:
            self._release(request)

    def process_request(self, request: "HttpRequest") -> None:
        if self._gauge is None or (self._exclude and self._exclude.matches(request.path)):
            return None  # excluded: no flag is set, so _release is a no-op too
        try:
            self._gauge.inc()
            setattr(request, _IN_PROGRESS_FLAG, True)
        except Exception as e:
            logger.warning("Failed to track in-flight request", extra={"error": str(e)})
        return None

    def _release(self, request: "HttpRequest") -> None:
        """Decrement once per tracked request; the request flag makes it idempotent."""
        if self._gauge is None or not request.__dict__.pop(_IN_PROGRESS_FLAG, False):
            return
        try:
            self._gauge.dec()
        except Exception as e:
            logger.warning("Failed to release in-flight request", extra={"error": str(e)})

    def process_response(self, request: "HttpRequest", response: "HttpResponse") -> "HttpResponse":
        if self._exclude and self._exclude.matches(request.path):
            return response
        try:
            context = get_request_context()
            duration_ms = context.duration_ms or 0.0
            status_code = context.status or getattr(response, "status_code", 500)
            observe_request(
                method=context.method or "unknown",
                # Intentionally do NOT fall back to context.path: raw URLs are
                # unbounded and produce a Prometheus label series per attacker
                # probe. Aggregate unresolved requests under a single bucket.
                route=context.route or "unknown",
                status=int(status_code) if status_code is not None else 500,
                duration_seconds=duration_ms / 1000,
                tenant=context.tenant_id,
                db_queries=context.db_queries,
                db_time_seconds=context.db_time_ms / 1000,
            )
        except Exception as e:
            logger.warning("Failed to record metrics", extra={"error": str(e)}, exc_info=True)
        return response
