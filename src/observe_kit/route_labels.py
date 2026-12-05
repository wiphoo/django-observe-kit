"""Bounded ``route`` labels for requests that matched no URL pattern (#295).

The label is always one of three constants and is never derived from the request path,
so it cannot add series (cardinality contract: ``tests/unit/test_metrics_cardinality.py``).
"""

from __future__ import annotations

import os
from typing import Optional
from urllib.parse import unquote, urlsplit

ROUTE_STATIC = "static"
ROUTE_UNMATCHED = "unmatched"
ROUTE_UNKNOWN = "unknown"
ROUTE_LABELS = frozenset({ROUTE_STATIC, ROUTE_UNMATCHED, ROUTE_UNKNOWN})

_SETTING = "CLASSIFY_UNRESOLVED_ROUTES"
_TRUE = frozenset({"true", "1", "yes", "y", "on", "t"})
_FALSE = frozenset({"false", "0", "no", "n", "off", "f"})


class RouteClassificationError(ValueError):
    """``OBSERVE_KIT['CLASSIFY_UNRESOLVED_ROUTES']`` is not a boolean."""


def get_classify_unresolved_routes() -> bool:
    """Read and validate ``CLASSIFY_UNRESOLVED_ROUTES`` (default ``True``).

    Kept out of ``get_observe_kit_settings()`` so a bad value only affects the code that
    uses it, never other components. Raises :class:`RouteClassificationError`.
    """
    try:
        from django.conf import settings as django_settings

        raw_config = getattr(django_settings, "OBSERVE_KIT", None)
    except Exception:
        raw_config = None
    config: dict[str, object] = raw_config if isinstance(raw_config, dict) else {}
    raw: object = (
        config[_SETTING] if _SETTING in config else os.environ.get(f"OBSERVE_KIT_{_SETTING}")
    )
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        # Empty means unset (e.g. a templated env var), not "off".
        return True
    if isinstance(raw, bool):
        return raw
    text = raw.strip().lower() if isinstance(raw, str) else None
    if text in _TRUE:
        return True
    if text in _FALSE:
        return False
    raise RouteClassificationError(
        f"observe_kit: OBSERVE_KIT[{_SETTING!r}]={raw!r} is invalid; expected a boolean."
    )


def static_path_prefix(static_url: object) -> Optional[str]:
    """Return the path prefix of ``STATIC_URL`` (``/x/`` form), or ``None`` to disable.

    A full CDN URL contributes its path only; a host-only URL or ``/`` yields ``None``
    so that not every request is labelled ``static``.
    """
    if not isinstance(static_url, str) or not static_url:
        return None
    # request.path is percent-decoded, so decode the (settings-derived) prefix too.
    path = unquote(urlsplit(static_url).path)
    if path.strip("/") == "":
        return None
    return "/" + path.strip("/") + "/"


def classify_unresolved_route(
    path: Optional[str], status: Optional[int], static_prefix: Optional[str]
) -> str:
    """Label a request without a resolved route. Returns only a module constant."""
    if static_prefix and path is not None and path.startswith(static_prefix):
        return ROUTE_STATIC
    if status == 404:
        return ROUTE_UNMATCHED
    return ROUTE_UNKNOWN
