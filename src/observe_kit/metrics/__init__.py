from typing import Any

from . import prometheus
from .db import QueryRecorder, wrap_connections
from .middleware import PrometheusRequestMiddleware
from .prometheus import (
    AUDIT_EVENTS,
    HTTP_REQUESTS_TOTAL,
    WAGTAIL_DELETED,
    WAGTAIL_PUBLISHED,
    WAGTAIL_UNPUBLISHED,
    guard_tenant_label,
    is_multiprocess,
    metrics_view,
    multiprocess_dir,
    observe_request,
)


def __getattr__(name: str) -> Any:
    """Serve the lazily built histograms (``HTTP_REQUEST_DURATION`` and friends)."""
    if name in _LAZY:
        return getattr(prometheus, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


_LAZY = frozenset(
    {
        "DB_QUERIES_PER_REQUEST",
        "DB_TIME_PER_REQUEST",
        "HTTP_REQUEST_DURATION",
        "HTTP_REQUESTS_IN_PROGRESS",
    }
)

__all__ = [
    "AUDIT_EVENTS",
    "DB_QUERIES_PER_REQUEST",
    "DB_TIME_PER_REQUEST",
    "HTTP_REQUESTS_IN_PROGRESS",
    "HTTP_REQUESTS_TOTAL",
    "HTTP_REQUEST_DURATION",
    "WAGTAIL_DELETED",
    "WAGTAIL_PUBLISHED",
    "WAGTAIL_UNPUBLISHED",
    "PrometheusRequestMiddleware",
    "QueryRecorder",
    "guard_tenant_label",
    "is_multiprocess",
    "metrics_view",
    "multiprocess_dir",
    "observe_request",
    "wrap_connections",
]
