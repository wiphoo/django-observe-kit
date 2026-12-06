"""A rejected Host must not make the kit log warnings or tracebacks (#320)."""

from __future__ import annotations

import logging
from typing import Any
from unittest.mock import Mock

import pytest
from django.http import HttpResponse
from django.test import RequestFactory, override_settings

from observe_kit.otel.middleware import TraceContextMiddleware
from observe_kit.tenant import resolve_tenant_id, safe_get_host

pytestmark = pytest.mark.usefixtures("recording_tracer")


@pytest.fixture(autouse=True)
def _only_good_host() -> Any:
    with override_settings(ALLOWED_HOSTS=["good.test"]):
        yield


class TestSafeGetHost:
    def test_allowed_host_is_returned(self) -> None:
        assert safe_get_host(RequestFactory().get("/", HTTP_HOST="good.test")) == "good.test"

    def test_rejected_host_is_none(self) -> None:
        assert safe_get_host(RequestFactory().get("/", HTTP_HOST="evil.test")) is None

    def test_object_without_get_host_is_none(self) -> None:
        assert safe_get_host(object()) is None

    def test_other_errors_propagate(self) -> None:
        request = Mock()
        request.get_host.side_effect = RuntimeError("boom")
        with pytest.raises(RuntimeError):
            safe_get_host(request)

    def test_tenant_is_none_for_rejected_host(self) -> None:
        assert resolve_tenant_id(RequestFactory().get("/", HTTP_HOST="a.evil.test")) is None


def test_span_is_created_without_host_attributes(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    middleware = TraceContextMiddleware(Mock(return_value=HttpResponse()))
    request = RequestFactory().get("/x/", HTTP_HOST="evil.test")
    middleware.process_request(request)
    span = request._observe_kit_span  # type: ignore[attr-defined]
    attrs = dict(span.attributes)
    assert attrs["url.path"] == "/x/"
    assert "server.address" not in attrs
    assert "http.host" not in attrs
    response = middleware.process_response(request, HttpResponse())
    assert len(response["X-Trace-Id"]) == 32
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


def test_rejected_host_pii_is_not_on_the_span() -> None:
    middleware = TraceContextMiddleware(Mock(return_value=HttpResponse()))
    request = RequestFactory().get("/x/", HTTP_HOST="alice@corp.example")
    middleware.process_request(request)
    span = request._observe_kit_span  # type: ignore[attr-defined]
    assert "alice" not in repr(dict(span.attributes))
    middleware.process_response(request, HttpResponse())


_STACK = [
    "observe_kit.otel.middleware.TraceContextMiddleware",
    "observe_kit.logging.middleware.RequestLoggingMiddleware",
    "observe_kit.metrics.middleware.PrometheusRequestMiddleware",
    "observe_kit.context_middleware.RequestContextMiddleware",
    "observe_kit.context_middleware.UserLoggingContextMiddleware",
    "observe_kit.sentry.middleware.SentryContextMiddleware",
    "observe_kit.drf.integration.DRFIntegrationMiddleware",
    "django.middleware.common.CommonMiddleware",  # the kit runs ahead of it, as documented
]


def test_rejected_host_log_volume_is_bounded(caplog: pytest.LogCaptureFixture) -> None:
    from django.test import Client

    caplog.set_level(logging.DEBUG)
    with override_settings(MIDDLEWARE=_STACK, ROOT_URLCONF="observe_kit.urls"):
        response = Client(HTTP_HOST="evil.test").get("/metrics")
    assert response.status_code == 400
    kit = [r for r in caplog.records if r.name.startswith("observe_kit")]
    assert not [r for r in kit if r.levelno >= logging.WARNING]
    assert not [r for r in kit if r.exc_info]
    assert len([r for r in caplog.records if r.name == "django.security.DisallowedHost"]) <= 1
