"""Shared fixtures for unit tests."""

import contextlib
import os
from collections.abc import Callable, Iterator
from typing import Any
from unittest.mock import patch

import pytest

from observe_kit.settings import ObserveKitSettings

_OBSERVE_KIT_SETTINGS_DEFAULTS: dict[str, Any] = {
    "configured": True,
    "service_name": None,
    "otel_endpoint": None,
    "log_level": "INFO",
    "pii_level": "BASIC",
    "pii_levels": None,
    "sentry_dsn": None,
    "sentry_environment": "production",
    "sentry_traces_sample_rate": 0.0,
    "enabled": True,
    "db_tracking": True,
    "pii_hash_salt": "",
    "extra_drop_headers": frozenset(),
    "extra_mask_fields": frozenset(),
    "extra_hash_fields": frozenset(),
    "trusted_proxies": [],
    "otel_sample_rate": None,
    "metrics_auth": "none",
    "metrics_token": None,
    "trust_incoming_trace_context": False,
    "trusted_trace_sources": [],
    "validate_middleware_order": True,
    "metrics_max_label_cardinality": 1000,
    "metrics_in_progress": True,
    "span_include_query": True,
}


def make_observe_kit_settings(**overrides: Any) -> ObserveKitSettings:
    """Build an ObserveKitSettings instance with sane test defaults."""
    return ObserveKitSettings(**{**_OBSERVE_KIT_SETTINGS_DEFAULTS, **overrides})  # type: ignore[arg-type]


@pytest.fixture(scope="session", autouse=True)
def configure_django():
    """Configure Django settings for unit tests.

    Note: We don't include observe_kit.audit in INSTALLED_APPS by default
    because it requires Django models to be fully configured, which causes
    circular dependency issues. Tests that need audit models should configure
    Django separately or use integration tests.
    """
    import django
    from django.conf import settings

    if not settings.configured:
        # Set DJANGO_SETTINGS_MODULE to avoid warnings
        os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tests.unit.test_settings")

        settings.configure(
            DEBUG=True,
            SECRET_KEY="test-secret-key",
            INSTALLED_APPS=[
                "django.contrib.contenttypes",
                "django.contrib.auth",
                "observe_kit",
                # Note: observe_kit.audit is excluded to avoid AppRegistryNotReady
                # Include it only in tests that specifically need it
                "rest_framework",
            ],
            AUTH_USER_MODEL="auth.User",
            DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}},
            REST_FRAMEWORK={},
            USE_TZ=True,
            ALLOWED_HOSTS=["*", "testserver", "localhost"],
        )
        django.setup()


@pytest.fixture
def observe_kit_settings() -> Callable[[dict[str, Any]], contextlib.AbstractContextManager[None]]:
    """Temporarily set django.conf.settings.OBSERVE_KIT and restore it afterwards."""
    from django.conf import settings as django_settings

    @contextlib.contextmanager
    def _set(config: dict[str, Any]) -> Iterator[None]:
        original = getattr(django_settings, "OBSERVE_KIT", None)
        setattr(django_settings, "OBSERVE_KIT", config)
        try:
            yield
        finally:
            if original is None:
                delattr(django_settings, "OBSERVE_KIT")
            else:
                setattr(django_settings, "OBSERVE_KIT", original)

    return _set


@pytest.fixture(autouse=True)
def _restore_pii_config() -> Iterator[None]:
    """Restore the raw global PII config (possibly None) and its levels after each test.

    ``configure_logging(pii_levels=...)`` installs a new config globally and
    ``configure_logging(pii_level=...)`` mutates the current one in place; either would
    otherwise leak into later tests in the same process (for example Sentry scrubbing
    resolving to ``NONE``).
    """
    import observe_kit.pii_rules as pii_rules

    before = pii_rules._global_pii_config
    levels = dict(before._levels) if before is not None else None
    yield
    if before is not None and levels is not None:
        before._levels = levels
    pii_rules._global_pii_config = before


@pytest.fixture
def recording_tracer() -> Iterator[tuple[Any, Any]]:
    """Give the OTel middleware its own recording tracer; never sets the global provider."""
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    with patch("observe_kit.otel.middleware.trace.get_tracer", provider.get_tracer):
        yield provider, exporter


@pytest.fixture(autouse=True)
def _reset_request_context() -> Iterator[None]:
    """Give every test a blank request context; several tests set a route and never reset it."""
    from observe_kit.context import reset_request_context

    reset_request_context()
    yield
    reset_request_context()


@pytest.fixture(autouse=True)
def _restore_sentry_client() -> Iterator[None]:
    """Put the process-wide Sentry client back after every test.

    ``init_sentry()`` (or ``sentry_sdk.init()``) installs a client on the global scope and its
    integrations patch the process once. A client left behind keeps recording: the logging
    integration then stores every later log call as a breadcrumb, and serializes those, with
    the ``repr`` of their values, whenever an error is logged. Tests that log objects whose
    ``repr`` logs again then loop through the SDK for minutes.
    """
    import sentry_sdk

    scope = sentry_sdk.get_global_scope()
    before = scope.client
    yield
    after = scope.client
    scope.set_client(before)
    if after.is_active() and after is not before:
        after.close(timeout=0)
