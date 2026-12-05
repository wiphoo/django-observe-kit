from __future__ import annotations

import importlib.util
import ipaddress
import logging
from typing import Any, Optional

from django.conf import settings as django_settings
from django.core.exceptions import ImproperlyConfigured
from django.utils.deprecation import MiddlewareMixin

from .conf import PII_SINK_LOGS
from .context import RequestContext, RequestTiming, get_request_context, set_request_context
from .metrics.db import QueryRecorder, wrap_connections
from .paths import matcher_for_signal
from .pii_rules import PiiLevel, effective_sets, get_pii_config, sanitize_mapping
from .proxies import _is_trusted_proxy, _parse_trusted_proxies
from .route_labels import (
    RouteClassificationError,
    classify_unresolved_route,
    get_classify_unresolved_routes,
    static_path_prefix,
)
from .settings import get_observe_kit_settings
from .tenant import resolve_tenant_id
from .typing import DjangoRequest, DjangoResponse

logger = logging.getLogger(__name__)

_WAGTAIL_INSTALLED: bool = importlib.util.find_spec("wagtail") is not None


class RequestContextMiddleware(MiddlewareMixin):
    """Build and store request context for each Django request."""

    pii_level: Optional[PiiLevel]

    def __init__(self, get_response: Optional[Any] = None, pii_level: Optional[str] = None) -> None:
        """Initialize request context middleware.

        Args:
            get_response: Django middleware get_response callable
            pii_level: Optional PII level for context headers/params
                      (defaults to 'logs' sink level).
                      If None, uses the per-sink PII configuration.
        """
        super().__init__(get_response)
        if pii_level is not None:
            self.pii_level = PiiLevel(pii_level)
        else:
            # Use logs sink level as default for context storage
            self.pii_level = None

        # Snapshot config at init — static for the process lifetime.
        cfg = get_observe_kit_settings()
        self._hash_salt = cfg.pii_hash_salt
        self._trusted_proxies = cfg.trusted_proxies
        self._db_tracking = cfg.db_tracking
        try:
            self._classify_routes = get_classify_unresolved_routes()
        except RouteClassificationError as exc:
            logger.warning("%s; using the default (enabled)", exc)
            self._classify_routes = True
        # Classification only feeds logs, spans and metrics: skip it when all three exclude it.
        try:
            self._excluded_by_all = [
                matcher_for_signal(cfg, s) for s in ("logging", "tracing", "metrics")
            ]
        except ImproperlyConfigured as exc:  # also observe_kit.E006; the other middleware raise
            logger.warning("%s; route classification is not skipped for excluded paths", exc)
            self._excluded_by_all = []
        self._static_prefix = static_path_prefix(getattr(django_settings, "STATIC_URL", None))
        # Pre-compute merged PII sets once so process_request skips set unions per request.
        self._drop, self._mask, self._hsh = effective_sets(
            cfg.extra_drop_headers, cfg.extra_mask_fields, cfg.extra_hash_fields
        )

    def process_request(self, request: DjangoRequest) -> None:
        try:
            context = RequestContext()
            context.method = request.method
            context.path = request.path
            context.remote_addr = _resolve_remote_addr(request, self._trusted_proxies)
            context.user_agent = request.META.get("HTTP_USER_AGENT")

            # Use per-sink PII config if available, otherwise use instance level
            if self.pii_level is None:
                pii_config = get_pii_config()
                level = pii_config.get_level(PII_SINK_LOGS)
            else:
                level = self.pii_level

            context.headers = sanitize_mapping(
                getattr(request, "headers", {}),
                level,
                self._drop,
                self._mask,
                self._hsh,
                self._hash_salt,
            )
            context.query_params = sanitize_mapping(
                getattr(request, "GET", {}),
                level,
                self._drop,
                self._mask,
                self._hsh,
                self._hash_salt,
            )
            context.user_id = _safe_str(getattr(getattr(request, "user", None), "id", None))
            context.tenant_id = resolve_tenant_id(request)

            # Detect framework
            context.framework = _detect_framework(request)

            # Carry over trace context recorded by TraceContextMiddleware for
            # THIS request. Reading the request-scoped attributes (rather than
            # the process-global context var) means a trace id left behind by a
            # prior request on a reused worker thread can never leak in. The
            # attributes are only set from a valid span, so no all-zero guard is
            # needed.
            trace_id = getattr(request, "_observe_kit_trace_id", None)
            span_id = getattr(request, "_observe_kit_span_id", None)
            if trace_id:
                context.trace_id = trace_id
            if span_id:
                context.span_id = span_id

            request._observe_kit_context = context
            set_request_context(context)
            request._observe_kit_timer = RequestTiming()

            if self._db_tracking:
                request._observe_kit_queries = QueryRecorder()
                request._observe_kit_remove_wrappers = wrap_connections(
                    request._observe_kit_queries
                )
            else:
                request._observe_kit_queries = None
                request._observe_kit_remove_wrappers = None
        except Exception as e:
            logger.warning(
                "Failed to initialize request context", extra={"error": str(e)}, exc_info=True
            )
            # Create minimal fallback context
            context = RequestContext()
            context.method = getattr(request, "method", None)
            context.path = getattr(request, "path", None)
            set_request_context(context)

    def process_view(
        self, request: DjangoRequest, view_func: Any, view_args: Any, view_kwargs: Any
    ) -> None:
        context = get_request_context()
        resolver_match = getattr(request, "resolver_match", None)
        if resolver_match and resolver_match.route:
            context.route = resolver_match.route
        elif resolver_match and resolver_match.view_name:
            context.route = resolver_match.view_name

    def process_exception(self, request: DjangoRequest, exception: Exception) -> None:
        """Ensure DB wrappers are removed even when the view raises an exception."""
        remover = getattr(request, "_observe_kit_remove_wrappers", None)
        if callable(remover):
            try:
                remover()
            except Exception as e:
                logger.warning(
                    "Failed to remove DB wrappers on exception",
                    extra={"error": str(e)},
                    exc_info=True,
                )
            finally:
                setattr(request, "_observe_kit_remove_wrappers", None)

    def _excluded_everywhere(self, request: DjangoRequest) -> bool:
        return bool(self._excluded_by_all) and all(
            m and m.matches(request.path) for m in self._excluded_by_all
        )

    def process_response(self, request: DjangoRequest, response: DjangoResponse) -> DjangoResponse:
        try:
            context = get_request_context()
            context.status = getattr(response, "status_code", None)
            if (
                self._classify_routes
                and context.route is None
                and not self._excluded_everywhere(request)
            ):
                context.route = classify_unresolved_route(
                    context.path, context.status, self._static_prefix
                )
                # Lets the span be renamed from the raw path to this bounded label.
                request._observe_kit_route_classified = True
            context.duration_ms = (
                request._observe_kit_timer.stop()
                if hasattr(request, "_observe_kit_timer")
                else None
            )
            if (
                hasattr(request, "_observe_kit_queries")
                and request._observe_kit_queries is not None
            ):
                context.db_queries = request._observe_kit_queries.count
                context.db_time_ms = request._observe_kit_queries.total_time * 1000
            remover = getattr(request, "_observe_kit_remove_wrappers", None)
            if callable(remover):
                remover()
        except Exception as e:
            logger.warning(
                "Failed to finalize request context", extra={"error": str(e)}, exc_info=True
            )
        return response


class UserLoggingContextMiddleware(MiddlewareMixin):
    """Expose the request context to all log entries during a request."""

    def process_request(self, request: DjangoRequest) -> None:
        if hasattr(request, "_observe_kit_context"):
            set_request_context(request._observe_kit_context)


def _safe_str(value: Optional[object]) -> Optional[str]:
    if value is None:
        return None
    value_str = str(value)
    return value_str or None


def _resolve_remote_addr(request: DjangoRequest, trusted_proxies: list[str]) -> Optional[str]:
    """Return the originating client IP, honouring X-Forwarded-For for trusted proxies.

    ``trusted_proxies`` entries are IPs or CIDR networks, or ``["*"]``.
    Appending proxies put the peer they saw LAST, so the leftmost entry is
    client-controlled. Walk right-to-left and return the first address that is
    not itself a trusted proxy. With ``["*"]`` the hop count is unknown, so the
    rightmost entry is used. An unparsable entry stops the walk and resolves
    to ``None`` (unresolved): never trust anything to the left of garbage, and never
    report the proxy itself as the client, which would pass a trusted-source allow-list.
    """
    remote_addr: Optional[str] = request.META.get("REMOTE_ADDR") or None
    if not trusted_proxies:
        return remote_addr
    wildcard = trusted_proxies == ["*"]
    nets = () if wildcard else _parse_trusted_proxies(tuple(trusted_proxies))
    if wildcard or _is_trusted_proxy(remote_addr, nets):
        xff: str = request.META.get("HTTP_X_FORWARDED_FOR") or ""
        for token in reversed(xff.split(",")) if xff else ():
            hop = token.strip()
            try:
                ipaddress.ip_address(hop)
            except ValueError:
                return None
            if wildcard or not _is_trusted_proxy(hop, nets):
                return hop
    return remote_addr


def _detect_framework(request: DjangoRequest) -> Optional[str]:
    """Detect the framework/interface for the request.

    Returns:
        - "wagtail_admin" for Wagtail admin requests
        - "django_admin" for Django admin requests
        - None for regular requests
    """
    path = request.path

    if _WAGTAIL_INSTALLED:
        # Wagtail admin typically uses /admin/ or /cms-admin/
        if path.startswith("/admin/") or path.startswith("/cms-admin/"):
            # Additional check: verify it's actually Wagtail admin
            try:
                import wagtail  # noqa: F401

                return "wagtail_admin"
            except ImportError:
                pass

    # Check for Django admin
    if path.startswith("/admin/"):
        return "django_admin"

    return None
