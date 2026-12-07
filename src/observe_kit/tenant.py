from __future__ import annotations

import logging
import re
from functools import lru_cache
from typing import TYPE_CHECKING, Any, Callable, Optional, TypeAlias, cast

from django.core.exceptions import DisallowedHost, ImproperlyConfigured
from django.utils.module_loading import import_string

from .proxies import is_trusted_peer
from .settings import get_observe_kit_settings

if TYPE_CHECKING:
    from django.http import HttpRequest

    RequestType: TypeAlias = HttpRequest
else:
    RequestType: TypeAlias = object


logger = logging.getLogger(__name__)

_TENANT_ID_RE = re.compile(r"[A-Za-z0-9._:-]{1,128}")  # 128 = AuditLog.tenant_id max_length
# Decimal or hex, as in the last part of any IPv4 spelling; no top-level domain looks like this.
_NUMERIC_LABEL_RE = re.compile(r"[0-9]+|0[xX][0-9a-fA-F]*")


def safe_get_host(request: RequestType) -> Optional[str]:
    """Return ``request.get_host()``, or None when the Host is rejected (``DisallowedHost``).

    The kit reads the host ahead of ``CommonMiddleware``; a rejected Host is Django's to
    report, so it is skipped here without logging. Other errors still propagate.
    """
    if not hasattr(request, "get_host"):
        return None
    try:
        return str(request.get_host())
    except DisallowedHost:
        return None


def _is_ip_host(host: str) -> bool:
    """Return whether ``host`` (optionally with a port) is an IP address, not a DNS name."""
    # A DNS name has no brackets and at most one colon (before the port): else IPv6.
    if host.startswith("[") or host.count(":") > 1:
        return True
    # Not ``ipaddress``: it rejects forms clients resolve as IPv4 (127.0.1, 0x7f.0.0.1).
    last_label = host.partition(":")[0].rstrip(".").rpartition(".")[2]
    return _NUMERIC_LABEL_RE.fullmatch(last_label) is not None


def _header_tenant(request: RequestType) -> Optional[str]:
    """Return ``X-Tenant-ID`` only when opted in, sent by a trusted proxy, and well-formed."""
    cfg = get_observe_kit_settings()
    if not cfg.tenant_header_trusted:
        return None
    peer = request.META.get("REMOTE_ADDR")
    if not is_trusted_peer(peer, cfg.trusted_proxies):
        return None
    value = request.META.get("HTTP_X_TENANT_ID")
    if value and _TENANT_ID_RE.fullmatch(value):
        return str(value)
    return None


@lru_cache(maxsize=8)
def load_tenant_resolver(path: str) -> Callable[[Any], Optional[str]]:
    """Import ``path``; raise ``ImproperlyConfigured`` naming TENANT_RESOLVER if unusable."""
    try:
        resolver = import_string(path)
    except ImportError as exc:
        raise ImproperlyConfigured(f"TENANT_RESOLVER {path!r} cannot be imported: {exc}") from exc
    if not callable(resolver):
        raise ImproperlyConfigured(f"TENANT_RESOLVER {path!r} is not callable")
    return cast("Callable[[Any], Optional[str]]", resolver)


def _resolver_tenant(request: RequestType, path: str) -> Optional[str]:
    """Return the resolver's result if well-formed; None on error, None, or a bad value."""
    resolver = load_tenant_resolver(path)
    try:
        value = resolver(request)
    except Exception:  # noqa: BLE001 - a tenant lookup must never fail the request
        logger.debug("TENANT_RESOLVER %s raised; ignoring", path, exc_info=True)
        return None
    if isinstance(value, str) and _TENANT_ID_RE.fullmatch(value):
        return value
    return None


def resolve_tenant_id(request: RequestType) -> Optional[str]:
    tenant = getattr(request, "tenant", None)
    if tenant:
        tenant_id = getattr(tenant, "id", None)
        if tenant_id is not None:
            return str(tenant_id)
    header_tenant = _header_tenant(request)
    if header_tenant:
        return header_tenant
    cfg = get_observe_kit_settings()
    if cfg.tenant_resolver:
        resolved = _resolver_tenant(request, cfg.tenant_resolver)
        if resolved:
            return resolved
    if not cfg.tenant_from_host:
        return None
    host = safe_get_host(request)
    if host and "." in host and not _is_ip_host(host):
        # A fully qualified name ("example.com.") is the same host without its final dot.
        parts = host.partition(":")[0].rstrip(".").split(".")
        # Only treat as subdomain if there are at least 3 parts (subdomain.domain.tld)
        # or if it's clearly a subdomain pattern (not just domain.tld)
        if len(parts) >= 3:
            subdomain = parts[0]
            # Same rule as the trusted header; ignore, never truncate (two could collide).
            if subdomain not in {"www", "localhost"} and _TENANT_ID_RE.fullmatch(subdomain):
                return str(subdomain)
        # For domain.tld format (2 parts), don't treat as tenant
        # This handles cases like "example.com" -> None
    return None
