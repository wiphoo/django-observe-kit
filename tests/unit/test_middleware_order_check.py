"""System check ``observe_kit.W003`` (middleware order) and the public validator."""

from __future__ import annotations

import pytest
from django.conf import settings
from django.test import override_settings

from observe_kit import checks
from observe_kit.checks import check_middleware_order, validate_middleware_order
from observe_kit.middleware_order import validate_middleware_order as pure_validator

OTEL = "observe_kit.otel.middleware.TraceContextMiddleware"
LOGGING = "observe_kit.logging.middleware.RequestLoggingMiddleware"
METRICS = "observe_kit.metrics.middleware.PrometheusRequestMiddleware"
CONTEXT = "observe_kit.context_middleware.RequestContextMiddleware"
USER = "observe_kit.context_middleware.UserLoggingContextMiddleware"
SENTRY = "observe_kit.sentry.middleware.SentryContextMiddleware"
CANONICAL = [OTEL, LOGGING, METRICS, CONTEXT, USER, SENTRY]
MISORDERED = [LOGGING, OTEL, METRICS, CONTEXT, USER, SENTRY]
ON = {"SERVICE_NAME": "x"}


def test_public_validator_is_the_pure_one() -> None:
    assert validate_middleware_order is pure_validator
    assert checks.validate_middleware_order(CANONICAL) == []


def test_old_private_names_are_aliases() -> None:
    from observe_kit import apps, middleware_order

    assert apps._validate_middleware_order is middleware_order.validate_middleware_order
    assert apps._CANONICAL_MIDDLEWARE_ORDER is middleware_order._CANONICAL_MIDDLEWARE_ORDER


def test_misordered_reports_one_w003_per_message() -> None:
    with override_settings(MIDDLEWARE=MISORDERED, OBSERVE_KIT=ON):
        msgs = check_middleware_order(None)
    assert len(msgs) == len(validate_middleware_order(MISORDERED)) >= 1
    assert {m.id for m in msgs} == {"observe_kit.W003"}
    assert {m.level for m in msgs} == {30}  # WARNING


def test_canonical_order_is_silent() -> None:
    with override_settings(MIDDLEWARE=CANONICAL, OBSERVE_KIT=ON):
        assert check_middleware_order(None) == []


def test_opt_out_is_silent() -> None:
    with override_settings(
        MIDDLEWARE=MISORDERED, OBSERVE_KIT={**ON, "VALIDATE_MIDDLEWARE_ORDER": False}
    ):
        assert check_middleware_order(None) == []


def test_no_kit_middleware_is_silent() -> None:
    with override_settings(
        MIDDLEWARE=["django.middleware.common.CommonMiddleware"], OBSERVE_KIT=ON
    ):
        assert check_middleware_order(None) == []


def test_missing_middleware_setting_is_silent() -> None:
    with override_settings(OBSERVE_KIT=ON):
        del settings.MIDDLEWARE
        assert check_middleware_order(None) == []


@pytest.mark.parametrize("obs", [{"ENABLED": False}, {"ENABLED": "false"}])
def test_disabled_is_silent(obs: dict[str, object]) -> None:
    with override_settings(MIDDLEWARE=MISORDERED, OBSERVE_KIT=obs):
        assert check_middleware_order(None) == []


def test_unconfigured_is_silent() -> None:
    with override_settings(MIDDLEWARE=MISORDERED, OBSERVE_KIT={}):
        del settings.OBSERVE_KIT
        assert check_middleware_order(None) == []


@pytest.mark.parametrize("obs", [{"METRICS_AUTH": "bogus"}, {"VALIDATE_MIDDLEWARE_ORDER": "ture"}])
def test_improperly_configured_is_silent(obs: dict[str, object]) -> None:
    with override_settings(MIDDLEWARE=MISORDERED, OBSERVE_KIT={**ON, **obs}):
        assert check_middleware_order(None) == []
