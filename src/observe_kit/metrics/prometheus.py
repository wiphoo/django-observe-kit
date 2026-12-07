from __future__ import annotations

import hmac
import logging
import os
import threading
from typing import TYPE_CHECKING, Any, Callable, Mapping, NamedTuple, Optional

from prometheus_client import CONTENT_TYPE_LATEST, Counter, Gauge, Histogram, generate_latest

if TYPE_CHECKING:
    from prometheus_client import CollectorRegistry

logger = logging.getLogger(__name__)

# Reserved sentinel used when cardinality is exceeded. Chosen to be highly
# unlikely to match any legitimate route or tenant value; an attacker sending
# this exact string is detected explicitly in ``admit()`` so the overflow
# bucket can never be polluted with attacker-supplied data.
OVERFLOW_LABEL = "__observe_kit_overflow__"


class _BoundedLabelSet:
    """Tracks seen label values up to ``max_size``; further values map to overflow.

    The cap is per-process (one ``_BoundedLabelSet`` per label name). Designed
    to keep Prometheus cardinality bounded when an upstream label source is
    attacker-controlled (raw paths, ``X-Tenant-Id`` headers, subdomains).

    Threadsafe: ``set.add``/``in`` are atomic in CPython, but we still guard
    the ``len`` check with a lock to avoid two callers each appending past
    the cap. Once the cap is reached the ``_full`` flag short-circuits the
    locked path so high-cardinality scans don't serialise on the mutex.
    """

    def __init__(self, max_size: int) -> None:
        self._max_size = max(0, max_size)
        self._seen: set[str] = set()
        self._full = False
        self._lock = threading.Lock()

    def admit(self, value: str) -> str:
        """Return ``value`` if under cap; else :data:`OVERFLOW_LABEL`.

        A request that supplies the sentinel string itself is collapsed too,
        so the overflow series can never be polluted with attacker-supplied
        data even if a client guesses the constant.
        """
        if self._max_size == 0:
            # Even with the cap disabled, an attacker submitting the literal
            # sentinel must not be allowed to forge "overflow" traffic.
            return OVERFLOW_LABEL if value == OVERFLOW_LABEL else value
        if value == OVERFLOW_LABEL:
            return OVERFLOW_LABEL
        # Fast path: already-known value (no lock; set membership is atomic).
        if value in self._seen:
            return value
        # Fast path: cap reached and value is unseen — no need to lock.
        if self._full:
            return OVERFLOW_LABEL
        with self._lock:
            if value in self._seen:
                return value
            if len(self._seen) >= self._max_size:
                self._full = True
                return OVERFLOW_LABEL
            self._seen.add(value)
            if len(self._seen) >= self._max_size:
                self._full = True
            return value

    def reset(self) -> None:
        with self._lock:
            self._seen.clear()
            self._full = False


_ROUTE_GUARD: Optional[_BoundedLabelSet] = None
_TENANT_GUARD: Optional[_BoundedLabelSet] = None
_GUARDS_LOCK = threading.Lock()


def _get_guards() -> tuple[_BoundedLabelSet, _BoundedLabelSet]:
    """Return (route_guard, tenant_guard); lazy-init from current settings."""
    global _ROUTE_GUARD, _TENANT_GUARD
    if _ROUTE_GUARD is not None and _TENANT_GUARD is not None:
        return _ROUTE_GUARD, _TENANT_GUARD
    with _GUARDS_LOCK:
        if _ROUTE_GUARD is None or _TENANT_GUARD is None:
            from observe_kit.settings import get_observe_kit_settings

            cap = get_observe_kit_settings().metrics_max_label_cardinality
            _ROUTE_GUARD = _BoundedLabelSet(cap)
            _TENANT_GUARD = _BoundedLabelSet(cap)
    return _ROUTE_GUARD, _TENANT_GUARD


def _reset_label_guards_for_tests() -> None:
    """Drop and re-create the route/tenant guards (test-only helper)."""
    global _ROUTE_GUARD, _TENANT_GUARD
    with _GUARDS_LOCK:
        _ROUTE_GUARD = None
        _TENANT_GUARD = None


def guard_tenant_label(value: Optional[str]) -> str:
    """Return a cardinality-bounded ``tenant`` label value.

    Wraps the per-process tenant guard so non-HTTP metric call sites
    (`AUDIT_EVENTS`, `WAGTAIL_PUBLISHED/UNPUBLISHED/DELETED`) inherit the
    same protection against attacker-controlled tenant IDs as the HTTP
    request path. ``None`` and empty values are mapped to ``"unknown"``
    before guarding.
    """
    _, tenant_guard = _get_guards()
    return tenant_guard.admit(value or "unknown")


HTTP_REQUESTS_TOTAL = Counter(
    "http_requests_total", "Total HTTP requests", ["method", "route", "status", "tenant"]
)


_IN_PROGRESS: Optional[Gauge] = None
_IN_PROGRESS_LOCK = threading.Lock()


def get_in_progress_gauge() -> Gauge:
    """Build the ``http_requests_in_progress`` gauge on first use.

    Lazy so ``METRICS_IN_PROGRESS=False`` never registers it and ``/metrics`` (including the
    multiprocess path, which reads files created at construction) emits no such series.
    No labels: the route is unknown when a request starts and tenant is attacker-influenced.
    ``livesum`` (ignored unless PROMETHEUS_MULTIPROC_DIR is set) sums live workers' values.
    """
    global _IN_PROGRESS
    with _IN_PROGRESS_LOCK:
        if _IN_PROGRESS is None:
            _IN_PROGRESS = Gauge(
                "http_requests_in_progress",
                "HTTP requests currently being handled",
                multiprocess_mode="livesum",
            )
    return _IN_PROGRESS


def _reset_in_progress_for_tests() -> None:
    """Unregister and drop the in-flight gauge (test-only helper)."""
    global _IN_PROGRESS
    from prometheus_client import REGISTRY

    with _IN_PROGRESS_LOCK:
        if _IN_PROGRESS is not None:
            REGISTRY.unregister(_IN_PROGRESS)
        _IN_PROGRESS = None


class _Histograms(NamedTuple):
    http_duration: Histogram
    db_queries: Histogram
    db_time: Histogram


_HISTOGRAMS: Optional[_Histograms] = None
_HISTOGRAMS_LOCK = threading.Lock()
_HISTOGRAM_NAMES = {
    "HTTP_REQUEST_DURATION": "http_duration",
    "DB_QUERIES_PER_REQUEST": "db_queries",
    "DB_TIME_PER_REQUEST": "db_time",
}


def _get_histograms() -> _Histograms:
    """Build the three histograms once per process, with buckets from current settings.

    Built lazily (like :func:`_get_guards`) so settings are read after Django is configured.
    Buckets are fixed from first use; changing them needs a restart (and, with
    ``PROMETHEUS_MULTIPROC_DIR``, an empty directory). Storage (in memory or multiprocess
    files) is chosen by ``prometheus_client`` at its import, so building late is safe.
    """
    global _HISTOGRAMS
    if _HISTOGRAMS is not None:
        return _HISTOGRAMS
    with _HISTOGRAMS_LOCK:
        if _HISTOGRAMS is None:
            from observe_kit.settings import get_metrics_buckets

            buckets = get_metrics_buckets()  # raises MetricsBucketsError naming the setting
            built: list[Histogram] = []
            try:
                for name, doc, labels, bounds in (
                    (
                        "http_request_duration_seconds",
                        "HTTP request duration in seconds",
                        ["method", "route", "status", "tenant"],
                        buckets.duration,
                    ),
                    (
                        "db_queries_per_request",
                        "Database queries executed per request",
                        ["route", "tenant"],
                        buckets.db_queries,
                    ),
                    (
                        "db_time_per_request_seconds",
                        "Database time spent per request",
                        ["route", "tenant"],
                        buckets.db_time,
                    ),
                ):
                    built.append(Histogram(name, doc, labels, buckets=bounds))
            except BaseException:
                from prometheus_client import REGISTRY

                for hist in built:  # a retry must not hit "Duplicated timeseries"
                    REGISTRY.unregister(hist)
                raise
            _HISTOGRAMS = _Histograms(*built)
    return _HISTOGRAMS


def _reset_histograms_for_tests() -> None:
    """Unregister and drop the histograms (test-only helper)."""
    global _HISTOGRAMS
    from prometheus_client import REGISTRY

    with _HISTOGRAMS_LOCK:
        if _HISTOGRAMS is not None:
            for hist in _HISTOGRAMS:
                REGISTRY.unregister(hist)
        _HISTOGRAMS = None


def __getattr__(name: str) -> Any:
    """Serve the public histogram names lazily (PEP 562)."""
    if name in _HISTOGRAM_NAMES:
        return getattr(_get_histograms(), _HISTOGRAM_NAMES[name])
    if name == "HTTP_REQUESTS_IN_PROGRESS":
        return get_in_progress_gauge()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


WAGTAIL_PUBLISHED = Counter("wagtail_pages_published_total", "Wagtail pages published", ["tenant"])
WAGTAIL_UNPUBLISHED = Counter(
    "wagtail_pages_unpublished_total", "Wagtail pages unpublished", ["tenant"]
)
WAGTAIL_DELETED = Counter("wagtail_pages_deleted_total", "Wagtail pages deleted", ["tenant"])

AUDIT_EVENTS = Counter("audit_events_total", "Total audit events emitted", ["tenant"])


_METHOD_LABELS = frozenset("GET HEAD POST PUT PATCH DELETE OPTIONS TRACE CONNECT".split())


def observe_request(
    method: str,
    route: str,
    status: int,
    duration_seconds: float,
    tenant: Optional[str],
    db_queries: int,
    db_time_seconds: float,
) -> None:
    route_guard, tenant_guard = _get_guards()
    route_label = route_guard.admit(route)
    tenant_label = tenant_guard.admit(tenant or "unknown")
    status_label = str(status)
    if method not in _METHOD_LABELS:
        method = "_OTHER"
    HTTP_REQUESTS_TOTAL.labels(method, route_label, status_label, tenant_label).inc()
    histograms = _get_histograms()
    histograms.http_duration.labels(method, route_label, status_label, tenant_label).observe(
        duration_seconds
    )
    histograms.db_queries.labels(route_label, tenant_label).observe(db_queries)
    histograms.db_time.labels(route_label, tenant_label).observe(db_time_seconds)


# Unlocked once-per-process flag: a race may log the notice twice (benign).
_UNAUTH_WARNING_EMITTED = False


def _reset_unauth_warning_for_tests() -> None:
    """Reset the once-per-process warning flag (test-only helper)."""
    global _UNAUTH_WARNING_EMITTED
    _UNAUTH_WARNING_EMITTED = False


def _maybe_warn_unauthenticated(cfg: Any) -> None:
    global _UNAUTH_WARNING_EMITTED
    if _UNAUTH_WARNING_EMITTED:
        return
    try:
        from django.conf import settings as django_settings

        debug = bool(getattr(django_settings, "DEBUG", False))
    except Exception:
        debug = False
    if debug:
        return
    if cfg.metrics_auth_explicit:
        return
    _UNAUTH_WARNING_EMITTED = True
    logger.warning(
        "observe_kit /metrics endpoint is exposed without authentication "
        "(METRICS_AUTH defaults to 'none') while DEBUG is False. Set METRICS_AUTH to "
        "'staff' or 'token' to prevent information disclosure, or set it to 'none' "
        "explicitly to silence this notice."
    )


def _check_metrics_auth(request: Any) -> Optional[Any]:
    """Return ``None`` when the request is allowed; otherwise an HttpResponse.

    Reads ``OBSERVE_KIT['METRICS_AUTH']`` (``"none"`` | ``"staff"`` | ``"token"``).
    Token comparison uses :func:`hmac.compare_digest` and rejects empty tokens.
    """
    from django.http import HttpResponse

    from observe_kit.settings import get_observe_kit_settings

    cfg = get_observe_kit_settings()
    mode = cfg.metrics_auth

    if mode == "none":
        _maybe_warn_unauthenticated(cfg)
        return None

    if mode == "staff":
        user = getattr(request, "user", None)
        is_authenticated = bool(getattr(user, "is_authenticated", False))
        is_staff = bool(getattr(user, "is_staff", False))
        if is_authenticated and is_staff:
            return None
        return HttpResponse(status=403)

    if mode == "token":
        expected = cfg.metrics_token or ""
        header = request.META.get("HTTP_AUTHORIZATION", "")
        # HTTP auth schemes are case-insensitive per RFC 7235 §2.1, so accept
        # "Bearer", "bearer", "BEARER", and any other casing. Use str.split with
        # maxsplit=1 to tolerate any whitespace run between scheme and token.
        provided = ""
        parts = header.split(None, 1)
        if len(parts) == 2 and parts[0].lower() == "bearer":
            provided = parts[1]
        # compare_digest rejects non-ASCII str, so compare bytes. Django decodes header
        # bytes as latin-1; the configured token is matched against its UTF-8 bytes.
        if (
            expected
            and provided
            and hmac.compare_digest(
                expected.encode("utf-8", "surrogateescape"),
                provided.encode("latin-1", "backslashreplace"),
            )
        ):
            return None
        return HttpResponse(status=401)

    # Defence in depth: settings.py rejects unknown modes; never fail open.
    return HttpResponse(status=403)


def effective_multiprocess_env(environ: Optional[Mapping[str, str]] = None) -> Optional[str]:
    """The raw value ``prometheus_client`` uses, or ``None`` when neither name is present.

    ``prometheus_client`` enables multiprocess mode when EITHER name is present; the upper
    case name wins when both are, even if empty, and the deprecated lowercase name is used
    only when the upper case one is absent. May return ``""`` (present but empty).
    """
    env = os.environ if environ is None else environ
    if "PROMETHEUS_MULTIPROC_DIR" in env:
        return env["PROMETHEUS_MULTIPROC_DIR"]
    return env.get("prometheus_multiproc_dir")


def multiprocess_dir() -> Optional[str]:
    """Return the multiprocess directory from the environment, or ``None`` if disabled.

    ``prometheus_client`` switches every metric to mmap-file storage when this variable
    is set before it is first imported, so it is read per call, never from Django settings.
    An empty value counts as disabled here (and is reported by ``observe_kit.E003``).
    """
    return effective_multiprocess_env() or None


def is_multiprocess() -> bool:
    return multiprocess_dir() is not None


def storage_is_in_memory() -> bool:
    """True when ``prometheus_client`` chose in-memory storage (env var set too late)."""
    from prometheus_client import values

    return bool(values.ValueClass is values.MutexValue)


STORAGE_IMPORT_ORDER_MESSAGE = (
    "PROMETHEUS_MULTIPROC_DIR is set, but prometheus_client already chose in-memory storage. "
    "It must be set in the process environment before prometheus_client is imported "
    "(not in settings.py, and before any library imports prometheus_client)."
)


def _build_registry() -> "CollectorRegistry":
    """Fresh registry aggregating every worker's files (built per scrape, as documented)."""
    from django.core.exceptions import ImproperlyConfigured
    from prometheus_client import CollectorRegistry, multiprocess

    if storage_is_in_memory():
        raise ImproperlyConfigured(STORAGE_IMPORT_ORDER_MESSAGE)
    registry = CollectorRegistry()
    try:
        multiprocess.MultiProcessCollector(registry, path=multiprocess_dir())
    except ValueError as exc:
        raise ImproperlyConfigured(
            f"PROMETHEUS_MULTIPROC_DIR={multiprocess_dir()!r} is not an existing directory."
        ) from exc
    return registry


class metrics_view:  # noqa: N801 - align with Django-style class-based view
    """Django view exposing Prometheus metrics with optional access control."""

    @classmethod
    def as_view(cls, **initkwargs: Any) -> Callable[..., Any]:
        def view(request: Any) -> Any:
            denied = _check_metrics_auth(request)
            if denied is not None:
                return denied
            _get_histograms()  # HELP/TYPE lines exist before the first request
            output = generate_latest(_build_registry()) if is_multiprocess() else generate_latest()
            return cls._build_response(output)

        return view

    @staticmethod
    def _build_response(payload: bytes) -> Any:
        from django.http import HttpResponse

        return HttpResponse(payload, content_type=CONTENT_TYPE_LATEST)
