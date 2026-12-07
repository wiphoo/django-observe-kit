"""ObserveKitSettings: load library configuration from Django settings + env vars.

Priority for each key: OBSERVE_KIT dict in Django settings → environment variable → default.

Minimal setup::

    # settings.py
    INSTALLED_APPS = [..., "observe_kit"]

    OBSERVE_KIT = {
        "SERVICE_NAME": "my-app",
        "OTEL_ENDPOINT": "http://localhost:4318",
    }

All keys are optional. OTEL tracing is only initialised when SERVICE_NAME is set.
Sentry is only initialised when SENTRY_DSN is set.
"""

from __future__ import annotations

import math
import os
from dataclasses import dataclass
from typing import Dict, FrozenSet, List, NamedTuple, Optional, Tuple, cast

from django.core.exceptions import ImproperlyConfigured

METRICS_AUTH_MODES = ("none", "staff", "token")
"""Accepted ``METRICS_AUTH`` values (single source for resolver and system check)."""

DEFAULT_DURATION_BUCKETS: Tuple[float, ...] = (
    0.005,
    0.01,
    0.025,
    0.05,
    0.1,
    0.25,
    0.5,
    1,
    2.5,
    5,
    10,
)
DEFAULT_DB_TIME_BUCKETS: Tuple[float, ...] = (0.01, 0.05, 0.1, 0.25, 0.5, 1, 2, 5)
DEFAULT_DB_QUERIES_BUCKETS: Tuple[float, ...] = (1, 5, 10, 25, 50, 100, 250)


class InvalidBooleanSettingError(ImproperlyConfigured):
    """A boolean ``OBSERVE_KIT`` setting holds a value that is not a recognised boolean."""


class MetricsBucketsError(ImproperlyConfigured):
    """A ``METRICS_*_BUCKETS`` setting is not a valid, increasing list of positive numbers."""


def parse_buckets(setting: str, raw: object) -> Tuple[float, ...]:
    """Validate a bucket setting: a list/tuple of numbers or a comma-separated string.

    Raises :class:`MetricsBucketsError` (naming ``setting``) instead of falling back to the
    defaults: a silently ignored bucket typo would leave the wrong resolution unnoticed.
    """

    def fail(reason: str) -> MetricsBucketsError:
        return MetricsBucketsError(
            f"observe_kit: OBSERVE_KIT[{setting!r}]={raw!r} is invalid; {reason}."
        )

    items: List[object]
    if isinstance(raw, str):
        items = [piece.strip() for piece in raw.split(",")]
    elif isinstance(raw, (list, tuple)):
        items = list(raw)
    else:
        raise fail("expected a list of numbers or a comma-separated string")
    values: List[float] = []
    for item in items:
        if isinstance(item, bool):
            raise fail("booleans are not numbers")
        try:
            values.append(float(item))  # type: ignore[arg-type]
        except (TypeError, ValueError):
            raise fail(f"{item!r} is not a number") from None
    if not values:
        raise fail("at least one bucket is required")
    if not all(math.isfinite(v) and v > 0 for v in values):
        raise fail("every bucket must be finite and greater than 0 (+Inf is added automatically)")
    if any(a >= b for a, b in zip(values, values[1:])):
        raise fail("buckets must be strictly increasing")
    return tuple(values)


class MetricsBuckets(NamedTuple):
    """Validated histogram bucket bounds (see :func:`get_metrics_buckets`)."""

    duration: Tuple[float, ...]
    db_time: Tuple[float, ...]
    db_queries: Tuple[float, ...]


def get_metrics_buckets() -> MetricsBuckets:
    """Read and validate the ``METRICS_*_BUCKETS`` settings.

    Kept out of :func:`get_observe_kit_settings` so a bad bucket value only affects the
    metrics code that uses it (``/metrics``, the first observed request and
    ``manage.py check``), never other components. Raises :class:`MetricsBucketsError`.
    """
    try:
        from django.conf import settings as django_settings

        raw_config = getattr(django_settings, "OBSERVE_KIT", None)
    except Exception:
        raw_config = None
    user_config: dict[str, object] = raw_config if isinstance(raw_config, dict) else {}

    def read(name: str, default: Tuple[float, ...]) -> Tuple[float, ...]:
        raw = user_config[name] if name in user_config else os.environ.get(f"OBSERVE_KIT_{name}")
        return default if raw is None else parse_buckets(name, raw)

    return MetricsBuckets(
        duration=read("METRICS_DURATION_BUCKETS", DEFAULT_DURATION_BUCKETS),
        db_time=read("METRICS_DB_TIME_BUCKETS", DEFAULT_DB_TIME_BUCKETS),
        db_queries=read("METRICS_DB_QUERIES_BUCKETS", DEFAULT_DB_QUERIES_BUCKETS),
    )


@dataclass
class ObserveKitSettings:
    """Resolved configuration for the observe_kit library."""

    configured: bool
    """True when the OBSERVE_KIT Django setting is present and valid."""

    service_name: Optional[str]
    """OTEL service name. Tracing is skipped when None."""

    otel_endpoint: Optional[str]
    """Base OTLP HTTP endpoint, e.g. ``http://localhost:4318``.
    Exporters append ``/v1/traces`` and ``/v1/logs`` automatically.
    Falls back to OpenTelemetry SDK default (localhost:4318) when None.
    """

    log_level: str
    """Python logging level (DEBUG / INFO / WARNING / ERROR / CRITICAL)."""

    pii_level: str
    """Global PII sanitisation level applied to all sinks when pii_levels is None."""

    pii_levels: Optional[Dict[str, str]]
    """Per-sink PII levels (logs / otel / sentry / audit). Overrides pii_level."""

    sentry_dsn: Optional[str]
    """Sentry DSN. Sentry integration is skipped when None."""

    sentry_environment: str
    """Sentry environment tag, e.g. ``production`` or ``staging``."""

    sentry_traces_sample_rate: float
    """Sentry performance tracing sample rate (0.0–1.0)."""

    enabled: bool
    """Master switch. When False, AppConfig.ready() is a no-op."""

    db_tracking: bool
    """Enable per-request DB query tracking (slight performance overhead)."""

    pii_hash_salt: str
    """Salt prepended before hashing PII values (e.g. IP, user-agent).
    Set to a secret per-environment value to prevent rainbow-table reversal.
    """

    extra_drop_headers: FrozenSet[str]
    """Additional header names (lowercase) to drop beyond the built-in set."""

    extra_mask_fields: FrozenSet[str]
    """Additional field names (lowercase) to mask beyond the built-in set."""

    extra_hash_fields: FrozenSet[str]
    """Additional field names (lowercase) to hash beyond the built-in set."""

    trusted_proxies: List[str]
    """List of trusted proxy IPs (or ``["*"]`` for any proxy).
    When non-empty, ``X-Forwarded-For`` is used to resolve the client IP.
    """

    otel_sample_rate: Optional[float]
    """Trace sampling ratio (0.0–1.0). None means 100% sampling (ALWAYS_ON)."""

    metrics_auth: str
    """Access-control mode for the Prometheus ``/metrics`` endpoint.

    One of ``"none"`` (allow all, warns when ``DEBUG`` is False), ``"staff"``
    (require ``request.user.is_staff``), or ``"token"`` (require an
    ``Authorization: Bearer <token>`` header matching :attr:`metrics_token`).
    Defaults to ``"none"`` for backwards compatibility; invalid values raise
    :class:`~django.core.exceptions.ImproperlyConfigured` (fail closed).
    """

    metrics_token: Optional[str]
    """Bearer token required when :attr:`metrics_auth` is ``"token"``.

    Compared via :func:`hmac.compare_digest`. An empty or missing token
    rejects every request, even when the client sends an empty header.
    """

    trust_incoming_trace_context: bool
    """Master switch for honouring inbound W3C ``traceparent`` / ``tracestate``.

    Defaults to ``False`` because most Django apps run at the network edge,
    where any client can forge trace headers and poison trace storage. When
    ``False``, every inbound trace context is dropped and a fresh root span
    is started — :attr:`trusted_trace_sources` is ignored. Set to ``True``
    for mesh-internal services that need end-to-end trace propagation, then
    optionally restrict to specific IPs via :attr:`trusted_trace_sources`.
    """

    trusted_trace_sources: List[str]
    """Optional IP / CIDR allow-list that restricts trust when
    :attr:`trust_incoming_trace_context` is ``True``.

    Empty list (default) means "trust every inbound trace when the global
    flag is on". A non-empty list narrows trust to requests whose resolved
    client IP (proxy-aware via :attr:`trusted_proxies`) matches one of the
    entries. Ignored entirely when :attr:`trust_incoming_trace_context` is
    ``False`` — the global flag is a hard off-switch. IPv4 and IPv6
    addresses or CIDR blocks are accepted; malformed entries are ignored.
    """

    validate_middleware_order: bool
    """Warn at startup when ``django.conf.settings.MIDDLEWARE`` contains
    observe_kit middlewares in an order that will cause silent data loss
    (e.g. trace_id missing from logs, duration_ms missing from metrics).
    Advisory only; never raises.
    """

    metrics_max_label_cardinality: int
    """Per-process cap on distinct values for the ``route`` and ``tenant``
    Prometheus labels. Values beyond the cap collapse to a reserved sentinel
    to prevent attacker-controlled inputs (raw paths, ``X-Tenant-Id``
    headers, subdomains) from inflating the time-series count. Set to ``0``
    to disable the cap. Default ``1000``.
    """

    tenant_header_trusted: bool = False
    """Honour the ``X-Tenant-ID`` request header as a tenant source. Default
    ``False``: the header is client-controlled, so it is ignored unless this is
    enabled AND ``REMOTE_ADDR`` is in :attr:`trusted_proxies` (the proxy must
    set/overwrite the header). Accepted values must match ``[A-Za-z0-9._:-]{1,128}``;
    anything else is treated as "no tenant". ``request.tenant`` and the host
    subdomain are unaffected.
    """

    tenant_from_host: bool = True
    """Derive the tenant from the Host subdomain (``acme.example.com`` -> ``acme``) when
    nothing earlier resolved one. Default ``True`` (unchanged behaviour). ``False`` skips
    that step, so a bare ``acme.example.com`` yields no tenant.
    """

    tenant_resolver: Optional[str] = None
    """Dotted path to a ``Callable[[HttpRequest], Optional[str]]`` giving the tenant id.
    Consulted after ``request.tenant`` and the trusted ``X-Tenant-ID`` header, before the
    Host subdomain. The result must match ``[A-Za-z0-9._:-]{1,128}`` or it is dropped;
    ``None`` or an exception falls through. An unimportable path is ``observe_kit.E008``.
    """

    metrics_in_progress: bool = True
    """Track the ``http_requests_in_progress`` gauge in ``PrometheusRequestMiddleware``.
    Default ``True``; one unlabelled series. Set ``False`` to emit no such series.
    """
    span_include_query: bool = True
    """Include the sanitised query string in the span ``http.target`` attribute.
    Default ``True``. ``False`` exports the scrubbed request path only: no query key
    or value reaches the span.
    """
    exclude_paths: Tuple[object, ...] = ()
    """Raw ``EXCLUDE_PATHS`` entries, applied to logs, traces and metrics. Not validated here
    (see :mod:`observe_kit.paths` and ``observe_kit.E006``) so a bad entry cannot stop startup."""

    exclude_paths_logging: Tuple[object, ...] = ()
    """Raw extra entries for request logs only (added to :attr:`exclude_paths`)."""

    exclude_paths_tracing: Tuple[object, ...] = ()
    """Raw extra entries for tracing only (added to :attr:`exclude_paths`)."""

    exclude_paths_metrics: Tuple[object, ...] = ()
    """Raw extra entries for Prometheus metrics only (added to :attr:`exclude_paths`)."""

    metrics_auth_explicit: bool = False
    """True when ``METRICS_AUTH`` was set (non-``None`` dict value or env var), not defaulted."""

    @property
    def effective_pii_levels(self) -> Dict[str, str]:
        """Per-sink PII levels, expanding the global level when pii_levels is None."""
        if self.pii_levels:
            return self.pii_levels
        return {
            "logs": self.pii_level,
            "otel": self.pii_level,
            "sentry": self.pii_level,
            "audit": self.pii_level,
        }


def _as_frozenset_lower(raw: object) -> FrozenSet[str]:
    if isinstance(raw, (list, tuple, set, frozenset)):
        return frozenset(str(item).lower() for item in raw)
    return frozenset()


def _as_raw_entries(raw: object) -> Tuple[object, ...]:
    """Normalise a path-list setting to a tuple without validating the entries."""
    if raw is None or raw == "":
        return ()
    if isinstance(raw, (list, tuple)):
        return tuple(raw)
    if isinstance(raw, (set, frozenset)):
        return tuple(sorted(raw, key=repr))
    if isinstance(raw, str):
        return tuple(part.strip() for part in raw.split(",") if part.strip())
    return (raw,)


def get_observe_kit_settings() -> ObserveKitSettings:
    """Load :class:`ObserveKitSettings` from Django settings and environment variables.

    Reading precedence for each key:
    1. ``OBSERVE_KIT`` dict in ``django.conf.settings`` (if key is present)
    2. The corresponding environment variable (if set)
    3. Hardcoded default

    Safe to call before Django is fully initialised — returns all defaults if
    ``django.conf.settings`` is not yet configured or ``OBSERVE_KIT`` is absent.
    """
    user_config: dict[str, object] = {}
    try:
        from django.conf import settings as django_settings

        raw_user_config = getattr(django_settings, "OBSERVE_KIT", None)
        configured = isinstance(raw_user_config, dict)
        user_config = cast(dict[str, object], raw_user_config) if configured else {}
    except Exception:
        configured = False

    def _get(key: str, env_var: Optional[str] = None, default: object = None) -> object:
        if key in user_config:
            return user_config[key]
        if env_var:
            val = os.environ.get(env_var)
            if val is not None:
                return val
        return default

    raw_sample_rate = _get("SENTRY_TRACES_SAMPLE_RATE", default=0.0)
    try:
        sample_rate = float(raw_sample_rate)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        sample_rate = 0.0

    raw_enabled = _get("ENABLED", default=True)
    enabled = _as_bool(raw_enabled)

    raw_db_tracking = _get("DB_TRACKING", default=True)
    db_tracking = _as_bool(raw_db_tracking)

    pii_levels = _get("PII_LEVELS", default=None)

    raw_otel_sample_rate = _get("OTEL_SAMPLE_RATE", default=None)
    otel_sample_rate: Optional[float]
    if raw_otel_sample_rate is not None:
        try:
            parsed = float(raw_otel_sample_rate)  # type: ignore[arg-type]
            otel_sample_rate = max(0.0, min(1.0, parsed))
        except (TypeError, ValueError):
            otel_sample_rate = None
    else:
        otel_sample_rate = None

    raw_trusted = _get("TRUSTED_PROXIES", default=None)
    trusted_proxies: List[str] = list(raw_trusted) if isinstance(raw_trusted, (list, tuple)) else []

    raw_trust_trace = _get(
        "TRUST_INCOMING_TRACE_CONTEXT", "OBSERVE_KIT_TRUST_INCOMING_TRACE_CONTEXT", default=False
    )
    # Strict bool parsing: only canonical truthy strings enable trust. Refuses
    # to interpret "0", "no", "off" as truthy — security-sensitive flag. Empty
    # or whitespace-only means "not set": the default False.
    trust_incoming_trace_context = _as_strict_bool(
        raw_trust_trace, default=False, name="TRUST_INCOMING_TRACE_CONTEXT"
    )

    raw_trace_sources = _get(
        "TRUSTED_TRACE_SOURCES", "OBSERVE_KIT_TRUSTED_TRACE_SOURCES", default=None
    )
    if isinstance(raw_trace_sources, (list, tuple)):
        trusted_trace_sources = [str(x) for x in raw_trace_sources]
    elif isinstance(raw_trace_sources, str) and raw_trace_sources:
        trusted_trace_sources = [s.strip() for s in raw_trace_sources.split(",") if s.strip()]
    else:
        trusted_trace_sources = []

    raw_validate_order = _get(
        "VALIDATE_MIDDLEWARE_ORDER", "OBSERVE_KIT_VALIDATE_MIDDLEWARE_ORDER", default=True
    )
    # Strict bool: recognise "0"/"no"/"off" as False, not True (_as_bool treats
    # everything except "false" as True). Empty or whitespace-only means "not
    # set": the default True, so a blank templated env var doesn't disable the
    # validator.
    validate_middleware_order = _as_strict_bool(
        raw_validate_order, default=True, name="VALIDATE_MIDDLEWARE_ORDER"
    )

    raw_max_cardinality = _get(
        "METRICS_MAX_LABEL_CARDINALITY", "OBSERVE_KIT_METRICS_MAX_LABEL_CARDINALITY", default=1000
    )
    # _get returns `object`; int() accepts str / SupportsInt at runtime.
    try:
        parsed_cap: int = int(raw_max_cardinality)  # type: ignore[call-overload]
    except (TypeError, ValueError):
        metrics_max_label_cardinality = 1000
    else:
        metrics_max_label_cardinality = max(0, parsed_cap)

    raw_tenant_header = _get(
        "TENANT_HEADER_TRUSTED", "OBSERVE_KIT_TENANT_HEADER_TRUSTED", default=False
    )
    tenant_header_trusted = _as_strict_bool(
        raw_tenant_header, default=False, name="TENANT_HEADER_TRUSTED"
    )

    tenant_from_host = _as_strict_bool(
        _get("TENANT_FROM_HOST", "OBSERVE_KIT_TENANT_FROM_HOST", default=True),
        default=True,
        name="TENANT_FROM_HOST",
    )
    raw_resolver = _get("TENANT_RESOLVER", "OBSERVE_KIT_TENANT_RESOLVER")
    tenant_resolver = str(raw_resolver).strip() or None if raw_resolver else None

    metrics_in_progress = _as_strict_bool(
        _get("METRICS_IN_PROGRESS", "OBSERVE_KIT_METRICS_IN_PROGRESS", default=True),
        default=True,
        name="METRICS_IN_PROGRESS",
    )

    span_include_query = _as_strict_bool(
        _get("SPAN_INCLUDE_QUERY", "OBSERVE_KIT_SPAN_INCLUDE_QUERY", default=True),
        default=True,
        name="SPAN_INCLUDE_QUERY",
    )

    extra_drop_headers = _as_frozenset_lower(_get("EXTRA_DROP_HEADERS", default=None))
    extra_mask_fields = _as_frozenset_lower(_get("EXTRA_MASK_FIELDS", default=None))
    extra_hash_fields = _as_frozenset_lower(_get("EXTRA_HASH_FIELDS", default=None))

    # A ``None`` dict value counts as not set, so the env var and default still apply.
    raw_metrics_auth = user_config.get("METRICS_AUTH")
    if raw_metrics_auth is None:
        raw_metrics_auth = os.environ.get("OBSERVE_KIT_METRICS_AUTH")
    metrics_auth_explicit = raw_metrics_auth is not None
    # Normalise case and surrounding whitespace ("Token", " none "); anything else
    # fails closed rather than silently disabling authentication.
    metrics_auth = str(raw_metrics_auth).strip().lower() if raw_metrics_auth is not None else "none"
    if metrics_auth not in METRICS_AUTH_MODES:
        raise ImproperlyConfigured(
            f"observe_kit: OBSERVE_KIT['METRICS_AUTH']={raw_metrics_auth!r} is invalid; "
            f"expected one of {', '.join(repr(m) for m in METRICS_AUTH_MODES)}."
        )

    raw_metrics_token = _get("METRICS_TOKEN", "OBSERVE_KIT_METRICS_TOKEN", None)
    metrics_token = str(raw_metrics_token) if raw_metrics_token else None

    return ObserveKitSettings(
        configured=configured,
        service_name=_get("SERVICE_NAME", "OTEL_SERVICE_NAME") or None,  # type: ignore[arg-type]
        otel_endpoint=_get("OTEL_ENDPOINT", "OTEL_EXPORTER_OTLP_ENDPOINT") or None,  # type: ignore[arg-type]
        log_level=str(_get("LOG_LEVEL", "LOG_LEVEL", "INFO")).strip().upper() or "INFO",
        pii_level=str(_get("PII_LEVEL", default="BASIC")).upper(),
        pii_levels=pii_levels if isinstance(pii_levels, dict) else None,
        sentry_dsn=_get("SENTRY_DSN", "SENTRY_DSN") or None,  # type: ignore[arg-type]
        sentry_environment=str(_get("SENTRY_ENVIRONMENT", "SENTRY_ENVIRONMENT", "production")),
        sentry_traces_sample_rate=sample_rate,
        enabled=enabled,
        db_tracking=db_tracking,
        pii_hash_salt=str(_get("PII_HASH_SALT", default="")),
        extra_drop_headers=extra_drop_headers,
        extra_mask_fields=extra_mask_fields,
        extra_hash_fields=extra_hash_fields,
        trusted_proxies=trusted_proxies,
        otel_sample_rate=otel_sample_rate,
        metrics_auth=metrics_auth,
        metrics_auth_explicit=metrics_auth_explicit,
        metrics_token=metrics_token,
        trust_incoming_trace_context=trust_incoming_trace_context,
        trusted_trace_sources=trusted_trace_sources,
        validate_middleware_order=validate_middleware_order,
        metrics_max_label_cardinality=metrics_max_label_cardinality,
        tenant_header_trusted=tenant_header_trusted,
        tenant_from_host=tenant_from_host,
        tenant_resolver=tenant_resolver,
        metrics_in_progress=metrics_in_progress,
        span_include_query=span_include_query,
        exclude_paths=_as_raw_entries(_get("EXCLUDE_PATHS", "OBSERVE_KIT_EXCLUDE_PATHS")),
        exclude_paths_logging=_as_raw_entries(
            _get("EXCLUDE_PATHS_LOGGING", "OBSERVE_KIT_EXCLUDE_PATHS_LOGGING")
        ),
        exclude_paths_tracing=_as_raw_entries(
            _get("EXCLUDE_PATHS_TRACING", "OBSERVE_KIT_EXCLUDE_PATHS_TRACING")
        ),
        exclude_paths_metrics=_as_raw_entries(
            _get("EXCLUDE_PATHS_METRICS", "OBSERVE_KIT_EXCLUDE_PATHS_METRICS")
        ),
    )


def _as_bool(value: object) -> bool:
    if isinstance(value, bool):
        return value
    return str(value).lower() != "false"


_STRICT_TRUE_VALUES_ORDERED = ("true", "1", "yes", "y", "on", "t")
_STRICT_FALSE_VALUES_ORDERED = ("false", "0", "no", "n", "off", "f")
_STRICT_TRUE_VALUES = frozenset(_STRICT_TRUE_VALUES_ORDERED)
_STRICT_FALSE_VALUES = frozenset(_STRICT_FALSE_VALUES_ORDERED)


def _as_strict_bool(value: object, default: bool, *, name: str) -> bool:
    """Parse a config value to bool using explicit truthy/falsy strings.

    Unlike :func:`_as_bool` (kept for legacy callers, treats any non-"false"
    string as ``True``), this function recognises only canonical truthy and
    falsy strings. ``None`` and an empty or whitespace-only string mean "not
    set" and return ``default``. Anything else raises
    :class:`InvalidBooleanSettingError` naming ``name``, so a typo never
    silently picks a default (or enables a trust flag).
    """
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    text = str(value).strip().lower()
    if not text:
        return default
    if text in _STRICT_TRUE_VALUES:
        return True
    if text in _STRICT_FALSE_VALUES:
        return False
    # The value is deliberately not echoed: it may be a mis-pasted secret.
    raise InvalidBooleanSettingError(
        f"observe_kit: OBSERVE_KIT[{name!r}] has an invalid value of type "
        f"{type(value).__name__}; expected a boolean or one of "
        f"{', '.join(_STRICT_TRUE_VALUES_ORDERED)} / {', '.join(_STRICT_FALSE_VALUES_ORDERED)} "
        "(any case), or empty for the default."
    )
