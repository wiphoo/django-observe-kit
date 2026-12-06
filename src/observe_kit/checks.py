"""Django system checks for observe_kit settings (run by ``manage.py check``).

Allocated ids (each must stay unique; they are allocated out of file order):

- E001: invalid ``METRICS_AUTH``
- E002: multiprocess storage import order
- E003: ``PROMETHEUS_MULTIPROC_DIR`` is empty
- E004: invalid metrics buckets
- E005: invalid ``CLASSIFY_UNRESOLVED_ROUTES``
- E006: invalid ``EXCLUDE_PATHS`` entry
- E007: unrecognised boolean setting
- E008: ``TENANT_RESOLVER`` not importable or not callable
- W001: token mode without a token
- W002: multiprocess directory missing or not writable
- W003: ``MIDDLEWARE`` order (misordered or missing observe_kit middleware)

Next free: E009, W004.
"""

from __future__ import annotations

import os
from typing import Any, List

from django.core.checks import CheckMessage, Error, Warning, register
from django.core.exceptions import ImproperlyConfigured

from observe_kit.middleware_order import validate_middleware_order as validate_middleware_order


@register()  # type: ignore[untyped-decorator]
def check_metrics_auth(app_configs: Any, **kwargs: Any) -> List[CheckMessage]:
    """Report an invalid ``METRICS_AUTH`` and a token mode without a token."""
    from observe_kit.settings import InvalidBooleanSettingError, get_observe_kit_settings

    try:
        cfg = get_observe_kit_settings()
    except InvalidBooleanSettingError:
        return []  # reported by observe_kit.E007
    except ImproperlyConfigured as exc:
        return [
            Error(
                str(exc),
                hint="Use one of the documented METRICS_AUTH values.",
                id="observe_kit.E001",
            )
        ]
    if cfg.metrics_auth == "token" and not cfg.metrics_token:
        return [
            Warning(
                "METRICS_AUTH is 'token' but METRICS_TOKEN is empty; "
                "every /metrics request will be rejected.",
                hint="Set OBSERVE_KIT['METRICS_TOKEN'].",
                id="observe_kit.W001",
            )
        ]
    return []


@register()  # type: ignore[untyped-decorator]
def check_metrics_buckets(app_configs: Any, **kwargs: Any) -> List[CheckMessage]:
    """Report an invalid ``METRICS_*_BUCKETS`` setting (``E002`` and ``E003`` are taken)."""
    from observe_kit.settings import MetricsBucketsError, get_metrics_buckets

    try:
        get_metrics_buckets()
    except MetricsBucketsError as exc:
        return [
            Error(
                str(exc),
                hint="Use a list of increasing positive numbers or a comma-separated string.",
                id="observe_kit.E004",
            )
        ]
    return []


@register()  # type: ignore[untyped-decorator]
def check_route_classification(app_configs: Any, **kwargs: Any) -> List[CheckMessage]:
    """Report an invalid ``CLASSIFY_UNRESOLVED_ROUTES`` setting."""
    from observe_kit.route_labels import RouteClassificationError, get_classify_unresolved_routes

    try:
        get_classify_unresolved_routes()
    except RouteClassificationError as exc:
        return [Error(str(exc), hint="Use true or false.", id="observe_kit.E005")]
    return []


@register()  # type: ignore[untyped-decorator]
def check_tenant_resolver(app_configs: Any, **kwargs: Any) -> List[CheckMessage]:
    """Report an unimportable or non-callable ``TENANT_RESOLVER`` (``observe_kit.E008``)."""
    from observe_kit.settings import get_observe_kit_settings
    from observe_kit.tenant import load_tenant_resolver

    try:
        path = get_observe_kit_settings().tenant_resolver
        if path:
            load_tenant_resolver(path)
    except ImproperlyConfigured as exc:
        if "TENANT_RESOLVER" in str(exc):
            return [Error(str(exc), hint="Set a dotted path to a callable.", id="observe_kit.E008")]
    return []


@register()  # type: ignore[untyped-decorator]
def check_boolean_settings(app_configs: Any, **kwargs: Any) -> List[CheckMessage]:
    """Report an unrecognised boolean setting (``observe_kit.E007``)."""
    from observe_kit.settings import InvalidBooleanSettingError, get_observe_kit_settings

    try:
        get_observe_kit_settings()
    except InvalidBooleanSettingError as exc:
        return [Error(str(exc), hint="Use true or false.", id="observe_kit.E007")]
    except ImproperlyConfigured:
        pass  # reported by another check (for example observe_kit.E001)
    return []


@register()  # type: ignore[untyped-decorator]
def check_exclude_paths(app_configs: Any, **kwargs: Any) -> List[CheckMessage]:
    """Report invalid ``EXCLUDE_PATHS*`` entries (``observe_kit.E006``)."""
    from observe_kit.paths import validate_entries
    from observe_kit.settings import get_observe_kit_settings

    try:
        cfg = get_observe_kit_settings()
    except ImproperlyConfigured:
        return []  # reported by observe_kit.E001 or observe_kit.E007
    settings = {
        "EXCLUDE_PATHS": cfg.exclude_paths,
        "EXCLUDE_PATHS_LOGGING": cfg.exclude_paths_logging,
        "EXCLUDE_PATHS_TRACING": cfg.exclude_paths_tracing,
        "EXCLUDE_PATHS_METRICS": cfg.exclude_paths_metrics,
    }
    return [
        Error(
            error,
            hint=(
                "Use '/exact/path' entries (matched against the percent-decoded request.path) "
                "or 're:<regex>' (matched with fullmatch)."
            ),
            id="observe_kit.E006",
        )
        for name, entries in settings.items()
        for error in validate_entries(entries, setting=name)
    ]


@register()  # type: ignore[untyped-decorator]
def check_multiprocess_dir(app_configs: Any, **kwargs: Any) -> List[CheckMessage]:
    """Validate the ``PROMETHEUS_MULTIPROC_DIR`` setup.

    Errors (the data would be wrong): ``E003`` the variable is set but empty, ``E002`` it was
    set after ``prometheus_client`` was imported. Warning: ``W002`` the directory is missing
    or not writable (it may be created later, e.g. by a pod init step).
    """
    from observe_kit.metrics.prometheus import (
        STORAGE_IMPORT_ORDER_MESSAGE,
        effective_multiprocess_env,
        multiprocess_dir,
        storage_is_in_memory,
    )

    if effective_multiprocess_env() == "":
        return [
            Error(
                "PROMETHEUS_MULTIPROC_DIR is set but empty. prometheus_client treats this as "
                "enabled, while /metrics serves the per-worker registry.",
                hint="Unset the variable, or set it to a directory path.",
                id="observe_kit.E003",
            )
        ]
    path = multiprocess_dir()
    if path is None:
        return []
    if storage_is_in_memory():
        return [
            Error(
                STORAGE_IMPORT_ORDER_MESSAGE,
                hint="Export the variable in the environment that starts the server.",
                id="observe_kit.E002",
            )
        ]
    if not (os.path.isdir(path) and os.access(path, os.W_OK)):
        return [
            Warning(
                f"PROMETHEUS_MULTIPROC_DIR={path!r} is not an existing writable directory; "
                "/metrics will raise until it exists.",
                hint=(
                    "Create the directory (writable, empty at start) "
                    "or unset PROMETHEUS_MULTIPROC_DIR."
                ),
                id="observe_kit.W002",
            )
        ]
    return []


@register()  # type: ignore[untyped-decorator]
def check_middleware_order(app_configs: Any, **kwargs: Any) -> List[CheckMessage]:
    """Report misordered observe_kit ``MIDDLEWARE`` entries (``observe_kit.W003``).

    Stays quiet, as the old startup log did, when ``OBSERVE_KIT`` is absent or
    ``ENABLED`` is false, when ``VALIDATE_MIDDLEWARE_ORDER`` is false, when the
    settings are invalid (reported by another check) or when no observe_kit
    middleware is listed.
    """
    from django.conf import settings

    from observe_kit.settings import get_observe_kit_settings

    try:
        cfg = get_observe_kit_settings()
    except ImproperlyConfigured:
        return []  # reported by observe_kit.E001 or observe_kit.E007
    if not (cfg.configured and cfg.enabled and cfg.validate_middleware_order):
        return []
    middleware = list(getattr(settings, "MIDDLEWARE", None) or [])
    return [
        Warning(
            msg,
            hint="See docs/middleware.md for the canonical order, or set "
            "OBSERVE_KIT['VALIDATE_MIDDLEWARE_ORDER'] = False.",
            id="observe_kit.W003",
        )
        for msg in validate_middleware_order(middleware)
    ]
