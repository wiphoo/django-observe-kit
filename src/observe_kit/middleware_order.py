"""Pure (Django-free) validator for the observe_kit middleware order."""

from __future__ import annotations

from typing import Sequence

# Canonical observe_kit middleware order. Reported order for missing-required
# warnings; matches docs/HYPERDX_QUICKSTART.md and examples/*/settings.py.
_OTEL = "observe_kit.otel.middleware.TraceContextMiddleware"
_LOGGING = "observe_kit.logging.middleware.RequestLoggingMiddleware"
_METRICS = "observe_kit.metrics.middleware.PrometheusRequestMiddleware"
_CONTEXT = "observe_kit.context_middleware.RequestContextMiddleware"
_USER = "observe_kit.context_middleware.UserLoggingContextMiddleware"
_DRF = "observe_kit.drf.integration.DRFIntegrationMiddleware"
_SENTRY = "observe_kit.sentry.middleware.SentryContextMiddleware"

_CANONICAL_MIDDLEWARE_ORDER: tuple[tuple[str, bool], ...] = (
    (_OTEL, True),
    (_LOGGING, True),
    (_METRICS, True),
    (_CONTEXT, True),
    (_USER, True),
    (_DRF, False),
    (_SENTRY, True),
)

# Behaviorally-significant ordering constraints expressed as (above, below) pairs
# in MIDDLEWARE list order. We *only* flag inversions of these pairs — pairs not
# listed (e.g. DRF↔Sentry, where DRF only does ``process_view`` and Sentry only
# ``process_request`` so their order is irrelevant) never produce warnings.
_MIDDLEWARE_ORDER_EDGES: tuple[tuple[str, str], ...] = (
    (_OTEL, _LOGGING),  # trace_id must be set before logging emits the record
    (_OTEL, _METRICS),  # trace_id must be set before metrics record the request
    # process_response runs bottom-up: CONTEXT must be BELOW logging/metrics so
    # its finalisation runs first, populating duration_ms/db_queries/status.
    (_LOGGING, _CONTEXT),
    (_METRICS, _CONTEXT),
    (_CONTEXT, _USER),  # USER re-binds the contextvar populated by CONTEXT
    (_OTEL, _SENTRY),  # Sentry scope needs trace context
    (_USER, _SENTRY),  # Sentry scope needs user_id
)


def validate_middleware_order(middleware: Sequence[str]) -> list[str]:
    """Return human-readable warnings for misordered observe_kit middleware.

    Pure function: no Django imports, no logging. Empty list means the
    observe_kit middlewares present in ``middleware`` satisfy every
    declared ordering edge and no required entries are missing.

    A user with no observe_kit middleware at all (programmatic usage) gets
    no warnings.
    """
    found: dict[str, int] = {}
    for idx, entry in enumerate(middleware):
        # Record the first occurrence if duplicates exist.
        if entry not in found:
            found[entry] = idx

    # Filter to observe_kit middlewares known to the canonical order.
    known = {path for path, _ in _CANONICAL_MIDDLEWARE_ORDER}
    present_with_idx = {path: idx for path, idx in found.items() if path in known}

    if not present_with_idx:
        return []

    warnings: list[str] = []

    # Edge check: only flag declared behaviorally-significant inversions.
    for above, below in _MIDDLEWARE_ORDER_EDGES:
        if above in present_with_idx and below in present_with_idx:
            if present_with_idx[above] > present_with_idx[below]:
                warnings.append(
                    f"observe_kit: MIDDLEWARE order — '{above}' "
                    f"(index {present_with_idx[above]}) should appear before "
                    f"'{below}' (index {present_with_idx[below]})."
                )

    # Iterate canonical order (a tuple, deterministic) for missing-required
    # warnings so log output is stable across runs.
    for path, required in _CANONICAL_MIDDLEWARE_ORDER:
        if required and path not in present_with_idx:
            warnings.append(f"observe_kit: MIDDLEWARE is missing required entry '{path}'.")

    return warnings
