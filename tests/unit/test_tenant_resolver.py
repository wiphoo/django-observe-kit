"""``TENANT_RESOLVER``: a dotted-path callable consulted after request.tenant and the header."""

from __future__ import annotations

import logging
from typing import Any, Optional

import pytest
from django.core.exceptions import ImproperlyConfigured
from django.test import RequestFactory

from observe_kit.checks import check_tenant_resolver
from observe_kit.tenant import resolve_tenant_id

_ME = __name__


def returns_acme(request: Any) -> Optional[str]:
    return "acme-r"


def returns_none(request: Any) -> Optional[str]:
    return None


def returns_bad(request: Any) -> Optional[str]:
    return "bad value!"


def returns_long(request: Any) -> Optional[str]:
    return "a" * 129


def boom(request: Any) -> Optional[str]:
    raise RuntimeError("nope")


not_callable = "text"


def _cfg(resolver: str, **extra: Any) -> dict[str, Any]:
    return {"TENANT_RESOLVER": f"{_ME}.{resolver}", **extra}


def _req(host: str = "sub.example.com", header: Optional[str] = None, tenant: Any = None) -> Any:
    extra: dict[str, str] = {"HTTP_HOST": host, "REMOTE_ADDR": "10.0.0.1"}
    if header:
        extra["HTTP_X_TENANT_ID"] = header
    request = RequestFactory().get("/", **extra)
    request.tenant = type("T", (), {"id": tenant})() if tenant else None
    return request


def test_resolver_beats_host(observe_kit_settings: Any) -> None:
    with observe_kit_settings(_cfg("returns_acme")):
        assert resolve_tenant_id(_req()) == "acme-r"


def test_resolver_works_with_host_off(observe_kit_settings: Any) -> None:
    with observe_kit_settings(_cfg("returns_acme", TENANT_FROM_HOST=False)):
        assert resolve_tenant_id(_req()) == "acme-r"


def test_request_tenant_beats_resolver(observe_kit_settings: Any) -> None:
    with observe_kit_settings(_cfg("returns_acme")):
        assert resolve_tenant_id(_req(tenant="t1")) == "t1"


def test_trusted_header_beats_resolver(observe_kit_settings: Any) -> None:
    cfg = _cfg("returns_acme", TENANT_HEADER_TRUSTED=True, TRUSTED_PROXIES=["*"])
    with observe_kit_settings(cfg):
        assert resolve_tenant_id(_req(header="hdr")) == "hdr"


def test_untrusted_header_does_not_block_resolver(observe_kit_settings: Any) -> None:
    with observe_kit_settings(_cfg("returns_acme")):
        assert resolve_tenant_id(_req(header="hdr")) == "acme-r"


@pytest.mark.parametrize(("host_off", "expected"), [(False, "sub"), (True, None)])
def test_none_falls_through_to_host(
    observe_kit_settings: Any, host_off: bool, expected: Optional[str]
) -> None:
    with observe_kit_settings(_cfg("returns_none", TENANT_FROM_HOST=not host_off)):
        assert resolve_tenant_id(_req()) == expected


@pytest.mark.parametrize("fn", ["returns_bad", "returns_long"])
def test_invalid_result_dropped_not_truncated(observe_kit_settings: Any, fn: str) -> None:
    with observe_kit_settings(_cfg(fn, TENANT_FROM_HOST=False)):
        assert resolve_tenant_id(_req()) is None


def test_exception_gives_none_and_debug_log(
    observe_kit_settings: Any, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.DEBUG, logger="observe_kit.tenant"):
        with observe_kit_settings(_cfg("boom", TENANT_FROM_HOST=False)):
            assert resolve_tenant_id(_req()) is None
    assert any("TENANT_RESOLVER" in r.getMessage() for r in caplog.records)


def test_env_var_sets_resolver(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OBSERVE_KIT_TENANT_RESOLVER", f"{_ME}.returns_acme")
    assert resolve_tenant_id(_req()) == "acme-r"


@pytest.mark.parametrize("path", ["no.such.module.fn", f"{_ME}.missing", f"{_ME}.not_callable"])
def test_bad_path_is_e008_and_raises(observe_kit_settings: Any, path: str) -> None:
    with observe_kit_settings({"TENANT_RESOLVER": path}):
        assert [m.id for m in check_tenant_resolver(None)] == ["observe_kit.E008"]
        with pytest.raises(ImproperlyConfigured, match="TENANT_RESOLVER"):
            resolve_tenant_id(_req())


def test_good_and_unset_are_silent(observe_kit_settings: Any) -> None:
    with observe_kit_settings(_cfg("returns_acme")):
        assert check_tenant_resolver(None) == []
    with observe_kit_settings({}):
        assert check_tenant_resolver(None) == []
