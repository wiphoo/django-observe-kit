"""Unit tests for observe_kit.settings — ObserveKitSettings loader."""

from __future__ import annotations

import os
from typing import Any
from unittest.mock import patch

import pytest
from django.core.exceptions import ImproperlyConfigured
from django.test import override_settings

from observe_kit.settings import get_observe_kit_settings

# ── Defaults ──────────────────────────────────────────────────────────────────


def test_defaults_when_observe_kit_absent() -> None:
    """All defaults are applied when OBSERVE_KIT setting is absent."""
    from observe_kit.settings import get_observe_kit_settings

    # Django is configured in conftest.py without OBSERVE_KIT
    cfg = get_observe_kit_settings()
    assert cfg.configured is False
    assert cfg.service_name is None
    assert cfg.otel_endpoint is None
    assert cfg.log_level == "INFO"
    assert cfg.pii_level == "BASIC"
    assert cfg.pii_levels is None
    assert cfg.sentry_dsn is None
    assert cfg.sentry_environment == "production"
    assert cfg.sentry_traces_sample_rate == 0.0
    assert cfg.enabled is True
    assert cfg.db_tracking is True


# ── Dict values ───────────────────────────────────────────────────────────────


def test_dict_service_name_overrides_default(observe_kit_settings: Any) -> None:
    from observe_kit.settings import get_observe_kit_settings

    with observe_kit_settings({"SERVICE_NAME": "my-svc"}):
        cfg = get_observe_kit_settings()
        assert cfg.configured is True
        assert cfg.service_name == "my-svc"


def test_dict_all_keys(observe_kit_settings: Any) -> None:
    with observe_kit_settings(
        {
            "SERVICE_NAME": "svc",
            "OTEL_ENDPOINT": "http://otel:4318",
            "LOG_LEVEL": "DEBUG",
            "PII_LEVEL": "SENSITIVE",
            "PII_LEVELS": {"logs": "NONE", "otel": "BASIC"},
            "SENTRY_DSN": "https://key@sentry.io/1",
            "SENTRY_ENVIRONMENT": "staging",
            "SENTRY_TRACES_SAMPLE_RATE": 0.5,
            "ENABLED": True,
            "DB_TRACKING": False,
        }
    ):
        from observe_kit.settings import get_observe_kit_settings

        cfg = get_observe_kit_settings()
        assert cfg.configured is True
        assert cfg.service_name == "svc"
        assert cfg.otel_endpoint == "http://otel:4318"
        assert cfg.log_level == "DEBUG"
        assert cfg.pii_level == "SENSITIVE"
        assert cfg.pii_levels == {"logs": "NONE", "otel": "BASIC"}
        assert cfg.sentry_dsn == "https://key@sentry.io/1"
        assert cfg.sentry_environment == "staging"
        assert cfg.sentry_traces_sample_rate == 0.5
        assert cfg.enabled is True
        assert cfg.db_tracking is False


# ── Env var fallbacks ─────────────────────────────────────────────────────────


def test_env_var_service_name_fallback(observe_kit_settings: Any) -> None:
    with observe_kit_settings({}):
        with patch.dict(os.environ, {"OTEL_SERVICE_NAME": "env-svc"}, clear=False):
            from observe_kit.settings import get_observe_kit_settings

            cfg = get_observe_kit_settings()
            assert cfg.service_name == "env-svc"


def test_env_var_otel_endpoint_fallback(observe_kit_settings: Any) -> None:
    with observe_kit_settings({}):
        with patch.dict(
            os.environ, {"OTEL_EXPORTER_OTLP_ENDPOINT": "http://collector:4318"}, clear=False
        ):
            from observe_kit.settings import get_observe_kit_settings

            cfg = get_observe_kit_settings()
            assert cfg.otel_endpoint == "http://collector:4318"


def test_dict_takes_precedence_over_env_var(observe_kit_settings: Any) -> None:
    with observe_kit_settings({"SERVICE_NAME": "dict-svc"}):
        with patch.dict(os.environ, {"OTEL_SERVICE_NAME": "env-svc"}, clear=False):
            from observe_kit.settings import get_observe_kit_settings

            cfg = get_observe_kit_settings()
            assert cfg.service_name == "dict-svc"


# ── Type coercions ────────────────────────────────────────────────────────────


def test_sample_rate_string_coercion(observe_kit_settings: Any) -> None:
    with observe_kit_settings({"SENTRY_TRACES_SAMPLE_RATE": "0.25"}):
        from observe_kit.settings import get_observe_kit_settings

        cfg = get_observe_kit_settings()
        assert cfg.sentry_traces_sample_rate == 0.25


def test_enabled_false_string(observe_kit_settings: Any) -> None:
    with observe_kit_settings({"ENABLED": "false"}):
        from observe_kit.settings import get_observe_kit_settings

        cfg = get_observe_kit_settings()
        assert cfg.enabled is False


def test_log_level_normalised_to_uppercase(observe_kit_settings: Any) -> None:
    with observe_kit_settings({"LOG_LEVEL": "debug"}):
        from observe_kit.settings import get_observe_kit_settings

        cfg = get_observe_kit_settings()
        assert cfg.log_level == "DEBUG"


# ── effective_pii_levels ──────────────────────────────────────────────────────


def test_effective_pii_levels_expands_global() -> None:
    from observe_kit.settings import get_observe_kit_settings

    cfg = get_observe_kit_settings()
    # pii_levels not set → global pii_level (BASIC) is broadcast to all sinks
    levels = cfg.effective_pii_levels
    assert all(v == "BASIC" for v in levels.values())
    assert set(levels) == {"logs", "otel", "sentry", "audit"}


def test_effective_pii_levels_uses_per_sink_when_set(observe_kit_settings: Any) -> None:
    per_sink = {"logs": "NONE", "otel": "SENSITIVE", "sentry": "BASIC", "audit": "NONE"}
    with observe_kit_settings({"PII_LEVELS": per_sink}):
        from observe_kit.settings import get_observe_kit_settings

        cfg = get_observe_kit_settings()
        assert cfg.effective_pii_levels == per_sink


# ── Master switch ─────────────────────────────────────────────────────────────


def test_enabled_false_bool(observe_kit_settings: Any) -> None:
    with observe_kit_settings({"ENABLED": False}):
        from observe_kit.settings import get_observe_kit_settings

        cfg = get_observe_kit_settings()
        assert cfg.enabled is False


@pytest.mark.parametrize("blank", ["", " ", "\t", "  \n"])
@pytest.mark.parametrize("via", ["env", "dict"])
@pytest.mark.parametrize(
    ("key", "attr", "default"),
    [
        ("METRICS_IN_PROGRESS", "metrics_in_progress", True),
        ("VALIDATE_MIDDLEWARE_ORDER", "validate_middleware_order", True),
        ("TRUST_INCOMING_TRACE_CONTEXT", "trust_incoming_trace_context", False),
        ("TENANT_HEADER_TRUSTED", "tenant_header_trusted", False),
        ("TENANT_FROM_HOST", "tenant_from_host", True),
    ],
)
def test_blank_boolean_uses_default(
    monkeypatch: pytest.MonkeyPatch, blank: str, via: str, key: str, attr: str, default: bool
) -> None:
    """An empty or whitespace-only value means "not set", from the env or the dict."""
    from django.test import override_settings

    from observe_kit.settings import get_observe_kit_settings

    config: dict[str, Any] = {}
    if via == "env":
        monkeypatch.setenv(f"OBSERVE_KIT_{key}", blank)
    else:
        config[key] = blank
    with override_settings(OBSERVE_KIT=config):
        assert getattr(get_observe_kit_settings(), attr) is default


_BOOL_KEYS = [
    ("METRICS_IN_PROGRESS", "metrics_in_progress"),
    ("VALIDATE_MIDDLEWARE_ORDER", "validate_middleware_order"),
    ("TRUST_INCOMING_TRACE_CONTEXT", "trust_incoming_trace_context"),
    ("TENANT_HEADER_TRUSTED", "tenant_header_trusted"),
    ("TENANT_FROM_HOST", "tenant_from_host"),
]


def test_blank_dict_key_wins_over_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """A blank key present in the dict is not overridden by the env var (documented)."""
    from django.test import override_settings

    from observe_kit.settings import get_observe_kit_settings

    monkeypatch.setenv("OBSERVE_KIT_METRICS_IN_PROGRESS", "false")
    with override_settings(OBSERVE_KIT={"METRICS_IN_PROGRESS": ""}):
        assert get_observe_kit_settings().metrics_in_progress is True


@pytest.mark.parametrize("bad", ["ture", "maybe", 2, [], "2", 1.0, 0.0, "1.0", "s3cr3t-token"])
@pytest.mark.parametrize("via", ["env", "dict"])
@pytest.mark.parametrize(("key", "attr"), _BOOL_KEYS)
def test_invalid_boolean_raises_with_setting_name(
    monkeypatch: pytest.MonkeyPatch, bad: Any, via: str, key: str, attr: str
) -> None:
    """The message names the setting and the type, never the raw value."""
    from django.test import override_settings

    from observe_kit.settings import InvalidBooleanSettingError, get_observe_kit_settings

    if via == "env":
        if not isinstance(bad, str):
            pytest.skip("environment values are always strings")
        monkeypatch.setenv(f"OBSERVE_KIT_{key}", bad)
        config: dict[str, Any] = {}
    else:
        config = {key: bad}
    with override_settings(OBSERVE_KIT=config):
        with pytest.raises(InvalidBooleanSettingError, match=key) as excinfo:
            get_observe_kit_settings()
    message = str(excinfo.value)
    assert type(bad).__name__ in message
    assert "true, 1, yes, y, on, t" in message
    assert str(bad) not in message.replace(key, "").replace("true, 1, yes, y, on, t", "")


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("TRUE", True),
        (" on ", True),
        ("t", True),
        (1, True),
        ("0", False),
        (" Off\t", False),
        ("f", False),
        (0, False),
        (False, False),
    ],
)
@pytest.mark.parametrize(("key", "attr"), _BOOL_KEYS)
def test_valid_boolean_spellings_still_parse(key: str, attr: str, raw: Any, expected: bool) -> None:
    from django.test import override_settings

    from observe_kit.settings import get_observe_kit_settings

    with override_settings(OBSERVE_KIT={key: raw}):
        assert getattr(get_observe_kit_settings(), attr) is expected


class TestSpanIncludeQuery:
    def test_default_true(self) -> None:
        with override_settings(OBSERVE_KIT={}):
            assert get_observe_kit_settings().span_include_query is True

    def test_dict_false(self) -> None:
        with override_settings(OBSERVE_KIT={"SPAN_INCLUDE_QUERY": False}):
            assert get_observe_kit_settings().span_include_query is False

    def test_env_off_and_blank(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("OBSERVE_KIT_SPAN_INCLUDE_QUERY", "off")
        with override_settings(OBSERVE_KIT={}):
            assert get_observe_kit_settings().span_include_query is False
        monkeypatch.setenv("OBSERVE_KIT_SPAN_INCLUDE_QUERY", " ")
        with override_settings(OBSERVE_KIT={}):
            assert get_observe_kit_settings().span_include_query is True

    def test_unrecognised_raises(self) -> None:
        with override_settings(OBSERVE_KIT={"SPAN_INCLUDE_QUERY": "ture"}):
            with pytest.raises(ImproperlyConfigured, match="SPAN_INCLUDE_QUERY"):
                get_observe_kit_settings()
