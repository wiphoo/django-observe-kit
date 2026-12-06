from __future__ import annotations

import logging
import os
from typing import Mapping

from django.apps import AppConfig

from .middleware_order import _CANONICAL_MIDDLEWARE_ORDER as _CANONICAL_MIDDLEWARE_ORDER
from .middleware_order import validate_middleware_order as _validate_middleware_order  # noqa: F401

logger = logging.getLogger(__name__)


def _multiple_workers_without_multiprocess(environ: Mapping[str, str]) -> bool:
    """True when ``WEB_CONCURRENCY`` > 1 but no multiprocess metrics directory is set."""
    try:
        workers = int(environ.get("WEB_CONCURRENCY", ""))
    except ValueError:
        return False
    from observe_kit.metrics.prometheus import effective_multiprocess_env

    return workers > 1 and not effective_multiprocess_env(environ)


class ObserveKitConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "observe_kit"
    verbose_name = "Observe Kit"

    def ready(self) -> None:
        """Auto-initialise observe_kit from the OBSERVE_KIT Django setting.

        Called once after all apps are loaded. Reads
        ``django.conf.settings.OBSERVE_KIT`` (optional dict) and initialises:

        - JSON structured logging (always, when ENABLED is True)
        - OpenTelemetry tracing + log export (when SERVICE_NAME is set)
        - Sentry SDK (when SENTRY_DSN is set)

        Users who prefer manual control can skip ``OBSERVE_KIT`` and call
        ``configure_logging()``, ``init_tracing()``, and ``init_sentry()``
        themselves — this method is a no-op when ``OBSERVE_KIT`` is absent.
        """
        from . import checks  # noqa: F401  (registers system checks)
        from .settings import get_observe_kit_settings

        cfg = get_observe_kit_settings()

        if not cfg.configured or not cfg.enabled:
            return

        # Warn about insecure configuration choices early so they surface in startup logs.
        if not cfg.pii_hash_salt:
            logger.warning(
                "observe_kit: PII_HASH_SALT is not set. "
                "Hashed PII values (IP, user-agent) are vulnerable to rainbow-table reversal. "
                "Set OBSERVE_KIT['PII_HASH_SALT'] to a secret per-environment value."
            )
        if cfg.trusted_proxies == ["*"]:
            logger.warning(
                "observe_kit: TRUSTED_PROXIES is set to ['*'], which trusts any proxy for "
                "X-Forwarded-For. This can allow clients to spoof their IP address. "
                "Consider restricting to explicit proxy IPs in production."
            )

        if _multiple_workers_without_multiprocess(os.environ):
            logger.warning(
                "observe_kit: WEB_CONCURRENCY=%s but PROMETHEUS_MULTIPROC_DIR is not set; "
                "/metrics counters will be per-worker and non-monotonic. "
                "See docs/metrics-multiprocess.md.",
                os.environ.get("WEB_CONCURRENCY"),
            )

        # Always configure structured JSON logging.
        try:
            from .logging import configure_logging
            from .logging.config import VALID_LOG_LEVELS

            level = cfg.log_level
            level_invalid = level not in VALID_LOG_LEVELS
            configure_logging(
                level="INFO" if level_invalid else level, pii_levels=cfg.effective_pii_levels
            )
            if level_invalid:
                # Never echo the value (it may be a mis-pasted secret); name the setting only.
                logger.warning(
                    "observe_kit: LOG_LEVEL is not one of DEBUG, INFO, WARNING, ERROR, CRITICAL; "
                    "falling back to INFO."
                )
        except Exception:
            logger.exception("observe_kit: failed to configure structured logging")

        # Initialise OTEL tracing (and OTEL log export) when a service name is given.
        if cfg.service_name:
            try:
                from .otel import init_tracing

                init_tracing(
                    service_name=cfg.service_name,
                    endpoint=cfg.otel_endpoint,
                    sample_rate=cfg.otel_sample_rate,
                )
            except Exception:
                logger.exception(
                    "observe_kit: failed to initialise OTel tracing",
                    extra={"service": cfg.service_name},
                )

        # Initialise Sentry when a DSN is provided.
        if cfg.sentry_dsn:
            try:
                from .sentry import init_sentry

                init_sentry(
                    dsn=cfg.sentry_dsn,
                    environment=cfg.sentry_environment,
                    traces_sample_rate=cfg.sentry_traces_sample_rate,
                )
            except Exception:
                logger.exception("observe_kit: failed to initialise Sentry")
