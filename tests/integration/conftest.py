"""Shared fixtures for integration tests.

Integration Test Categories:
============================

1. **External Service Tests** (require Docker)
   - Use fixtures: wait_for_prometheus, wait_for_otel_collector, wait_for_hyperdx
   - Run with: make integration-up && pytest -m integration

2. **Django Integration Tests** (no Docker needed)
   - Use fixtures: django_client, request_factory
   - Tests Django components working together (admin, models, middleware)

Fixture Categories:
===================

Service Fixtures (require `make integration-up`):
- wait_for_prometheus: Prometheus metrics server
- wait_for_otel_collector: OpenTelemetry Collector
- wait_for_hyperdx: HyperDX observability platform
- wait_for_services: All of the above

Django Fixtures (no Docker needed):
- configure_django: Auto-configures Django for tests
- django_client: Django test client
- otel_endpoint: OTEL endpoint URL (for configuration, not connectivity)
- prometheus_url: Prometheus URL (for configuration, not connectivity)

Usage:
======
Tests that need external services should explicitly depend on wait_for_* fixtures.
This ensures tests FAIL (not skip) when services are unavailable, making it clear
that the test requires infrastructure.

Example:
    def test_metrics_in_prometheus(wait_for_prometheus, django_client):
        # This test will FAIL if Prometheus is not running
        ...

    def test_django_admin_works(django_client):
        # This test only needs Django, no Docker services
        ...
"""

import logging
import os
import time
import uuid
from typing import Any, Callable, Generator

import pytest
import requests

pytestmark = pytest.mark.integration

# Note: Django imports are done inside fixtures to ensure Django is configured first


def _check_service(service_name: str, port: str, max_retries: int = 30) -> bool:
    """Check if a specific service is available.

    Args:
        service_name: Name of the service (prometheus, hyperdx, or otel_collector)
        port: Port number to check
        max_retries: Maximum number of retry attempts

    Returns:
        True if service is available, False otherwise
    """
    import socket

    for i in range(max_retries):
        try:
            if service_name == "prometheus":
                response = requests.get(f"http://localhost:{port}/-/healthy", timeout=2)
                if response.status_code in (200, 404):  # 404 is ok for some endpoints
                    return True
            elif service_name == "hyperdx":
                response = requests.get(f"http://localhost:{port}/health", timeout=2)
                if response.status_code in (200, 404):
                    return True
            else:  # otel-collector - check if OTLP HTTP receiver is responding
                # Try to make a request to the OTLP endpoint
                # Even a 400/405 response means the service is up
                try:
                    response = requests.post(
                        f"http://localhost:{port}/v1/traces",
                        timeout=2,
                        json={},
                        headers={"Content-Type": "application/json"},
                    )
                    # Any HTTP response (even errors) means the service is running
                    if response.status_code in (200, 400, 405, 404, 415):
                        return True
                except requests.exceptions.ConnectionError:
                    # Connection refused means service is down
                    pass
                except requests.exceptions.RequestException:
                    # Other errors might mean service is up but rejecting request
                    # Try TCP connection as fallback
                    try:
                        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                        sock.settimeout(2)
                        result = sock.connect_ex(("localhost", int(port)))
                        sock.close()
                        if result == 0:  # 0 means connection successful
                            return True
                    except (socket.error, ValueError):
                        pass
        except (requests.exceptions.RequestException, socket.error, ValueError):
            if i < max_retries - 1:
                time.sleep(1)
    return False


# =============================================================================
# Service Wait Fixtures (require Docker services)
# =============================================================================


@pytest.fixture(scope="session")
def wait_for_prometheus() -> Generator[None, None, None]:
    """Wait for Prometheus service to be ready.

    This fixture REQUIRES Prometheus to be running. If not available,
    tests will FAIL (not skip) to ensure integration tests test against real services.

    Usage:
        def test_something(wait_for_prometheus, prometheus_url):
            # Test will fail if Prometheus is not running
            ...

    Start services with: make integration-up
    """
    port = os.getenv("OBSERVE_KIT_INTEGRATION_PROMETHEUS_PORT", "9090")
    if not _check_service("prometheus", port):
        raise RuntimeError(
            f"Required Docker service Prometheus is not available on port {port}. "
            f"Please run 'make integration-up' to start the integration test stack."
        )
    yield


@pytest.fixture(scope="session")
def wait_for_otel_collector() -> Generator[None, None, None]:
    """Wait for OTEL Collector service to be ready.

    This fixture REQUIRES OTEL Collector to be running. If not available,
    tests will FAIL (not skip) to ensure integration tests test against real services.

    Usage:
        def test_tracing(wait_for_otel_collector, otel_http_endpoint):
            # Test will fail if OTEL Collector is not running
            ...

    Start services with: make integration-up
    """
    # Check the OTLP HTTP receiver port to verify collector is running
    http_port = os.getenv("OBSERVE_KIT_INTEGRATION_OTEL_COLLECTOR_OTLP_HTTP_PORT", "4318")
    if not _check_service("otel_collector", http_port):
        raise RuntimeError(
            f"Required Docker service OTEL Collector is not available on HTTP port {http_port}. "
            f"Please run 'make integration-up' to start the integration test stack."
        )
    yield


@pytest.fixture(scope="session")
def wait_for_hyperdx() -> Generator[None, None, None]:
    """Wait for HyperDX service to be ready.

    This fixture REQUIRES HyperDX to be running. If not available,
    tests will FAIL (not skip) to ensure integration tests test against real services.

    Start services with: make integration-up
    """
    port = os.getenv("OBSERVE_KIT_INTEGRATION_HYPERDX_PORT", "8080")
    if not _check_service("hyperdx", port):
        raise RuntimeError(
            f"Required Docker service HyperDX is not available on port {port}. "
            f"Please run 'make integration-up' to start the integration test stack."
        )
    yield


@pytest.fixture(scope="session")
def wait_for_services() -> Generator[None, None, None]:
    """Wait for all Docker services to be ready.

    This fixture REQUIRES all Docker services to be running. If services are not available,
    tests will FAIL (not skip) to ensure integration tests actually test against real services.

    For tests that only need specific services, use the individual fixtures:
    - wait_for_prometheus
    - wait_for_otel_collector
    - wait_for_hyperdx

    Start services with: make integration-up
    """
    services = {
        "otel_collector": os.getenv(
            "OBSERVE_KIT_INTEGRATION_OTEL_COLLECTOR_OTLP_HTTP_PORT", "4318"
        ),
        "prometheus": os.getenv("OBSERVE_KIT_INTEGRATION_PROMETHEUS_PORT", "9090"),
        "hyperdx": os.getenv("OBSERVE_KIT_INTEGRATION_HYPERDX_PORT", "8080"),
    }

    unavailable_services = []

    for service_name, port in services.items():
        if not _check_service(service_name, port):
            unavailable_services.append(f"{service_name} (port {port})")

    if unavailable_services:
        raise RuntimeError(
            f"Required Docker services are not available: {', '.join(unavailable_services)}. "
            f"Please run 'make integration-up' to start the integration test stack."
        )

    yield


# =============================================================================
# Django Configuration (no Docker needed)
# =============================================================================


@pytest.fixture(scope="session", autouse=True)
def configure_django() -> None:
    """Configure Django settings for integration tests.

    This fixture is auto-used and does NOT require Docker services.
    It configures Django with:
    - In-memory SQLite database
    - observe_kit middleware stack
    - Required Django apps (auth, admin, contenttypes)
    """
    import django
    from django.conf import settings as django_settings

    if not django_settings.configured:
        os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tests.integration.test_settings")

        django_settings.configure(
            DEBUG=True,
            SECRET_KEY="test-secret-key-for-integration-tests",
            INSTALLED_APPS=[
                "django.contrib.contenttypes",
                "django.contrib.auth",
                "django.contrib.admin",
                "rest_framework",
                "observe_kit",
                "observe_kit.audit",
            ],
            MIDDLEWARE=[
                "observe_kit.otel.middleware.TraceContextMiddleware",
                "observe_kit.logging.middleware.RequestLoggingMiddleware",
                "observe_kit.metrics.middleware.PrometheusRequestMiddleware",
                "observe_kit.context_middleware.RequestContextMiddleware",
                "observe_kit.context_middleware.UserLoggingContextMiddleware",
                "observe_kit.sentry.middleware.SentryContextMiddleware",
                "observe_kit.drf.integration.DRFIntegrationMiddleware",
            ],
            DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}},
            ROOT_URLCONF="observe_kit.urls",
            AUTH_USER_MODEL="auth.User",
            USE_TZ=True,
            ALLOWED_HOSTS=["*", "testserver", "localhost"],
            REST_FRAMEWORK={"DEFAULT_RENDERER_CLASSES": ["rest_framework.renderers.JSONRenderer"]},
        )
        django.setup()

        # Create database tables
        from django.core.management import call_command

        # Run migrations for Django apps
        call_command("migrate", verbosity=0, interactive=False)

        # observe_kit.audit tables created via its migration.


# =============================================================================
# Django Test Client Fixtures (no Docker needed)
# =============================================================================


@pytest.fixture
def django_client():
    """Django test client configured with observe_kit middleware.

    This fixture does NOT require Docker services. Use it for testing
    Django integration without external observability services.
    """
    from django.test import Client

    return Client()


@pytest.fixture
def request_factory():
    """Django request factory for creating mock requests.

    This fixture does NOT require Docker services.
    """
    from django.test import RequestFactory

    return RequestFactory()


# =============================================================================
# Endpoint URL Fixtures (configuration only, not connectivity)
# =============================================================================


@pytest.fixture
def otel_endpoint() -> str:
    """OTEL Collector gRPC endpoint URL.

    Note: This provides the URL for configuration purposes.
    For tests that need a running collector, also use wait_for_otel_collector.
    """
    port = os.getenv("OBSERVE_KIT_INTEGRATION_OTEL_COLLECTOR_OTLP_GRPC_PORT", "4317")
    return f"http://localhost:{port}"


@pytest.fixture
def otel_http_endpoint() -> str:
    """OTEL Collector HTTP endpoint URL.

    Note: This provides the URL for configuration purposes.
    For tests that need a running collector, also use wait_for_otel_collector.
    """
    port = os.getenv("OBSERVE_KIT_INTEGRATION_OTEL_COLLECTOR_OTLP_HTTP_PORT", "4318")
    return f"http://localhost:{port}"


@pytest.fixture
def prometheus_url() -> str:
    """Prometheus query URL.

    Note: This provides the URL for configuration purposes.
    For tests that need a running Prometheus, also use wait_for_prometheus.
    """
    port = os.getenv("OBSERVE_KIT_INTEGRATION_PROMETHEUS_PORT", "9090")
    return f"http://localhost:{port}"


@pytest.fixture
def hyperdx_url() -> str:
    """HyperDX query URL.

    Note: This provides the URL for configuration purposes.
    For tests that need a running HyperDX, also use wait_for_hyperdx.
    """
    port = os.getenv("OBSERVE_KIT_INTEGRATION_HYPERDX_PORT", "8080")
    return f"http://localhost:{port}"


# =============================================================================
# Redis (standalone, AUTH, Cluster) fixtures
# =============================================================================

REDIS_AUTH_PASSWORD = "observe-kit-test-pw"  # the redis-auth service's --requirepass
REDIS_LOGGER = "observe_kit.redis"
# Secret markers, built at run time so they are not in source context. RUN makes every key
# unique per process, so two runs against one server (xdist, shared stack) cannot clash.
ARG = "secret" + "-arg"
KEY = "secret" + "-key"
VALUE = "secret" + "val"
RUN = uuid.uuid4().hex[:10]


def _wait_until(ready: Callable[[], bool], timeout: float) -> str | None:
    """Poll until ``ready()``; return None on success, else the last problem seen."""
    deadline = time.monotonic() + timeout
    problem = "not ready"
    while True:
        try:
            if ready():
                return None
            problem = "not ready"
        except Exception as exc:
            problem = f"{type(exc).__name__}: {exc}"
        if time.monotonic() >= deadline:
            return problem
        time.sleep(0.5)


def _redis_port(env: str, default: str, **kwargs: Any) -> int:
    import redis

    port = int(os.getenv(env, default))

    def ping() -> bool:
        probe = redis.Redis(port=port, **kwargs)
        try:
            return bool(probe.ping())
        finally:
            probe.close()

    problem = _wait_until(ping, 30)
    if problem:
        raise RuntimeError(
            f"Required Docker service Redis is not available on port {port} ({problem}). "
            f"Please run 'make integration-up' to start the integration test stack."
        )
    return port


@pytest.fixture(scope="session")
def redis_port() -> int:
    """Port of the standalone Redis service (fails, never skips, when it is down)."""
    return _redis_port("OBSERVE_KIT_INTEGRATION_REDIS_PORT", "26379")


@pytest.fixture(scope="session")
def redis_auth_port() -> int:
    """Port of the Redis service that requires REDIS_AUTH_PASSWORD."""
    return _redis_port(
        "OBSERVE_KIT_INTEGRATION_REDIS_AUTH_PORT", "26380", password=REDIS_AUTH_PASSWORD
    )


@pytest.fixture(scope="session")
def redis_cluster_nodes() -> list[tuple[str, int]]:
    """The three cluster masters, once every node reports a healthy, fully covered cluster."""
    import redis

    first = int(os.getenv("OBSERVE_KIT_INTEGRATION_REDIS_CLUSTER_PORT", "27001"))
    nodes = [("127.0.0.1", first + i) for i in range(3)]

    def healthy() -> bool:
        for host, port in nodes:
            probe = redis.Redis(host=host, port=port)
            try:
                info = probe.cluster("info")
            finally:
                probe.close()
            if info["cluster_state"] != "ok" or int(info["cluster_slots_ok"]) != 16384:
                return False
        return True

    problem = _wait_until(healthy, 60)
    if problem:
        raise RuntimeError(
            f"Required Docker service redis-cluster is not healthy on ports {first}-{first + 2} "
            f"({problem}). Please run 'make integration-up' to start the integration test stack."
        )
    return nodes


class Redirect:
    """Make a Redis Cluster answer MOVED or ASK for the slot of ``key``.

    ``moved()`` migrates the slot (and any keys in it) to the next node; ``ask()`` leaves it
    half migrated. Call ``restore()`` in a ``finally`` block: it ends a half migration, moves
    the slot back to the node that owned it when the ``Redirect`` was made, and deletes the
    keys left in the slot, so repeated runs against one stack do not pile up state.
    """

    def __init__(self, nodes: list[tuple[str, int]], key: str) -> None:
        import redis
        from redis.cluster import key_slot

        self.ports = [port for _, port in nodes]
        self.admin = {p: redis.Redis(port=p, decode_responses=True) for p in self.ports}
        self.slot = key_slot(key.encode())
        self.origin = self._owner()

    def _owner(self) -> int:
        for start, end, primary, *_ in self.admin[self.ports[0]].execute_command("CLUSTER SLOTS"):
            if start <= self.slot <= end:
                return int(primary[1])
        raise AssertionError(f"no owner for slot {self.slot}")

    def _ids(self) -> dict[int, str]:
        return {p: self.admin[p].execute_command("CLUSTER MYID") for p in self.ports}

    def _target(self, src: int) -> int:
        return self.ports[(self.ports.index(src) + 1) % len(self.ports)]

    def _migrate(self, src: int, dst: int) -> None:
        ids = self._ids()
        slot = self.slot
        self.admin[dst].execute_command("CLUSTER SETSLOT", slot, "IMPORTING", ids[src])
        self.admin[src].execute_command("CLUSTER SETSLOT", slot, "MIGRATING", ids[dst])
        keys = self.admin[src].execute_command("CLUSTER GETKEYSINSLOT", slot, 100)
        if keys:
            self.admin[src].execute_command("MIGRATE", "127.0.0.1", dst, "", 0, 5000, "KEYS", *keys)
        for p in (dst, src, *(set(self.ports) - {src, dst})):
            self.admin[p].execute_command("CLUSTER SETSLOT", slot, "NODE", ids[dst])

    def moved(self) -> None:
        """Migrate the slot to the next node: clients with a stale map get MOVED."""
        src = self._owner()
        self._migrate(src, self._target(src))

    def ask(self) -> None:
        """Leave the slot half migrated: the owner answers ASK for keys it does not hold."""
        src = self._owner()
        ids = self._ids()
        dst = self._target(src)
        self.admin[dst].execute_command("CLUSTER SETSLOT", self.slot, "IMPORTING", ids[src])
        self.admin[src].execute_command("CLUSTER SETSLOT", self.slot, "MIGRATING", ids[dst])

    def restore(self) -> None:
        for p in self.ports:
            self.admin[p].execute_command("CLUSTER SETSLOT", self.slot, "STABLE")
        owner = self._owner()
        if owner != self.origin:
            self._migrate(owner, self.origin)
        keys = self.admin[self.origin].execute_command("CLUSTER GETKEYSINSLOT", self.slot, 1000)
        if keys:
            self.admin[self.origin].delete(*keys)
        for client in self.admin.values():
            client.close()


class RedisCapture:
    """Record spans, logs and metrics of ``init_redis()`` so a test can search them all."""

    def __init__(self, caplog: pytest.LogCaptureFixture) -> None:
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import SimpleSpanProcessor
        from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

        self.caplog = caplog
        self.exporter = InMemorySpanExporter()
        self.provider = TracerProvider()
        self.provider.add_span_processor(SimpleSpanProcessor(self.exporter))
        caplog.set_level(logging.DEBUG, logger=REDIS_LOGGER)

    def start(self, **init_kwargs: Any) -> None:
        from observe_kit.redis_integration import _reset_for_tests, init_redis

        _reset_for_tests()
        kwargs: dict[str, Any] = {
            "slow_ms": 0,
            "key_prefix": True,
            "tracer_provider": self.provider,
        }
        kwargs.update(init_kwargs)
        init_redis(**kwargs)

    def spans(self) -> tuple[Any, ...]:
        return tuple(self.exporter.get_finished_spans())

    def records(self) -> list[logging.LogRecord]:
        return [r for r in self.caplog.records if r.name == REDIS_LOGGER]

    def total(self, command: str, status: str = "ok") -> float:
        from prometheus_client import REGISTRY

        labels = {"command": command, "status": status}
        return REGISTRY.get_sample_value("redis_commands_total", labels) or 0.0

    def text(self) -> str:
        from prometheus_client import generate_latest

        parts = [span.to_json() for span in self.spans()]
        parts += [repr(vars(record)) for record in self.caplog.records]
        parts.append(generate_latest().decode())
        return "\n".join(parts)

    def assert_clean(self, *markers: str, logs: bool = True) -> None:
        """Assert no marker is in the spans, logs or metrics, and that they are not empty.

        An empty capture would pass any leak check, so spans and metrics must be present,
        and so must log records unless the test says it expects none (``logs=False``).
        """
        assert self.spans(), "no spans were captured, so nothing was checked"
        assert self.total_all(), "no redis_commands_total samples, so nothing was checked"
        if logs:
            assert self.records(), "no redis log records were captured, so nothing was checked"
        text = self.text()
        leaked = [m for m in markers if m in text]
        # name the marker only: the captured text may hold other secrets
        assert not leaked, f"leaked into spans, logs or metrics: {leaked}"

    def total_all(self) -> bool:
        from prometheus_client import generate_latest

        return "redis_commands_total{" in generate_latest().decode()


@pytest.fixture
def redis_capture(caplog: pytest.LogCaptureFixture) -> Generator[RedisCapture, None, None]:
    from observe_kit.redis_integration import _reset_for_tests

    yield RedisCapture(caplog)
    _reset_for_tests()
