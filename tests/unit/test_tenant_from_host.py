"""``TENANT_FROM_HOST`` switches the Host-subdomain tenant step off."""

from __future__ import annotations

from typing import Any

import pytest
from django.test import RequestFactory

from observe_kit.tenant import resolve_tenant_id


def _req(host: str = "acme.example.com") -> Any:
    request = RequestFactory().get("/", HTTP_HOST=host)
    request.tenant = None  # type: ignore[attr-defined]
    return request


def test_default_resolves_subdomain() -> None:
    assert resolve_tenant_id(_req()) == "acme"


@pytest.mark.parametrize(
    ("host", "expected"),
    [("example.com.", None), ("example.com.:8000", None), ("acme.example.com.", "acme")],
)
def test_trailing_dot_host_resolves_like_the_plain_name(host: str, expected: str | None) -> None:
    assert resolve_tenant_id(_req(host)) == expected


def test_off_ignores_host(observe_kit_settings: Any) -> None:
    with observe_kit_settings({"TENANT_FROM_HOST": False}):
        assert resolve_tenant_id(_req()) is None


def test_off_keeps_request_tenant(observe_kit_settings: Any) -> None:
    request = _req()
    request.tenant = type("T", (), {"id": "t1"})()
    with observe_kit_settings({"TENANT_FROM_HOST": False}):
        assert resolve_tenant_id(request) == "t1"


def test_off_keeps_trusted_header(observe_kit_settings: Any) -> None:
    request = RequestFactory().get(
        "/", HTTP_HOST="acme.example.com", REMOTE_ADDR="10.0.0.1", HTTP_X_TENANT_ID="hdr"
    )
    cfg = {"TENANT_FROM_HOST": False, "TENANT_HEADER_TRUSTED": True, "TRUSTED_PROXIES": ["*"]}
    with observe_kit_settings(cfg):
        assert resolve_tenant_id(request) == "hdr"


def test_env_var_turns_it_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OBSERVE_KIT_TENANT_FROM_HOST", "false")
    assert resolve_tenant_id(_req()) is None


def test_metrics_label_stays_unknown(observe_kit_settings: Any) -> None:
    from observe_kit.metrics.prometheus import _reset_label_guards_for_tests, guard_tenant_label

    _reset_label_guards_for_tests()
    with observe_kit_settings({"TENANT_FROM_HOST": False}):
        assert guard_tenant_label(resolve_tenant_id(_req())) == "unknown"


def test_audit_tenant_id_none_when_off(observe_kit_settings: Any) -> None:
    from observe_kit.audit.utils import audit

    with observe_kit_settings({"TENANT_FROM_HOST": False}):
        assert audit(action="x", request=_req()).tenant_id is None
