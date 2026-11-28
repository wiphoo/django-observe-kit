from __future__ import annotations

import logging
import math
import re
from typing import TYPE_CHECKING, Any, Dict, Optional

from ..conf import BODY_SECRET_KEYS, PII_SINK_AUDIT
from ..context import get_request_context
from ..metrics import AUDIT_EVENTS, guard_tenant_label
from ..pii_rules import PiiLevel, get_pii_config, sanitize_body, sanitize_query_params
from ..settings import get_observe_kit_settings
from ..tenant import resolve_tenant_id

if TYPE_CHECKING:
    from django.contrib.auth.models import AbstractUser

    from ..typing import DjangoRequest
    from .models import AuditLog

logger = logging.getLogger(__name__)

# NUL and lone surrogates: PostgreSQL stores neither, in text or in jsonb.
_UNSTORABLE_RE = re.compile("[\x00\ud800-\udfff]")


def _storable(node: Any) -> Any:
    """Replace what the database would reject, so that it cannot cost the audit row."""
    if isinstance(node, str):
        return _UNSTORABLE_RE.sub("\ufffd", node)
    if isinstance(node, dict):
        return {_storable(key): _storable(value) for key, value in node.items()}
    if isinstance(node, (list, tuple)):
        return [_storable(item) for item in node]
    if isinstance(node, float) and not math.isfinite(node):
        return str(node)  # JSON has no NaN / Infinity
    return node


def audit(
    actor: Optional[AbstractUser] = None,
    action: str = "",
    obj: Optional[Any] = None,
    extra: Optional[Dict[str, Any]] = None,
    request: Optional[DjangoRequest] = None,
    before: Optional[Dict[str, Any]] = None,
    after: Optional[Dict[str, Any]] = None,
) -> "AuditLog":
    """Create an immutable audit log entry.

    So that request data cannot cost the row, NUL and lone surrogates in
    ``extra`` / ``before`` / ``after`` / ``remote_addr`` / ``user_agent`` are
    stored as U+FFFD, non-finite floats as strings, and the last two are cut to
    their column length. ``action``, ``tenant_id`` and ``object_id`` identify
    the record and are never altered: the database may reject an invalid one.

    Args:
        actor: The user performing the action.
        action: A short identifier for the action (e.g. ``"page.publish"``).
        obj: The target object — its class name and PK are extracted automatically.
        extra: Arbitrary metadata. PII is sanitised before storage according to
               the ``audit`` sink PII level. Above ``NONE``, the values of
               ``conf.BODY_SECRET_KEYS`` (``password``, ``token``, ...) are
               stored as ``[Filtered]``; the same applies to ``before`` / ``after``.
        request: Optional Django request used to resolve ``remote_addr`` /
                 ``user_agent`` when a ``RequestContext`` is unavailable.
        before: Snapshot of the object state *before* the action. PII-sanitised
                and stored under ``extra["_before"]``.
        after: Snapshot of the object state *after* the action. PII-sanitised
               and stored under ``extra["_after"]``.
    """
    # Import here to avoid circular dependency during Django setup
    from .models import AuditLog

    context = get_request_context()
    # Prefer the request-scoped context (set by RequestContextMiddleware).
    # When the audit() call passes ``request`` directly (e.g. management
    # commands, signal handlers), fall back to the canonical resolver so
    # ``HTTP_X_TENANT_ID`` and subdomain-based tenants are honoured
    # consistently with the rest of the stack.
    #
    # The fallback path is wrapped in try/except because ``resolve_tenant_id``
    # may call ``request.get_host()``, which raises ``DisallowedHost`` for
    # invalid Host headers. Losing an audit row over a malformed header would
    # be a worse regression than missing the tenant tag — degrade to None.
    tenant_id = context.tenant_id
    if not tenant_id and request is not None:
        try:
            tenant_id = resolve_tenant_id(request)
        except Exception:  # noqa: BLE001 - audit must never raise on bad input
            logger.debug("audit: tenant resolution failed; recording row without tenant_id")
            tenant_id = None
    remote_addr = context.remote_addr or (request.META.get("REMOTE_ADDR") if request else None)
    user_agent = context.user_agent or (request.META.get("HTTP_USER_AGENT") if request else None)
    trace_id = context.trace_id

    pii_level: PiiLevel = get_pii_config().get_level(PII_SINK_AUDIT)
    cfg = get_observe_kit_settings()

    def _sanitize(data: Any) -> Any:
        return sanitize_body(
            data,
            pii_level,
            extra_drop=cfg.extra_drop_headers,
            extra_mask=cfg.extra_mask_fields,
            extra_hash=cfg.extra_hash_fields,
            hash_salt=cfg.pii_hash_salt,
            redact_keys=BODY_SECRET_KEYS,
        )

    # ``remote_addr`` / ``user_agent`` are stored as dedicated ``AuditLog``
    # columns, so they bypass the ``extra``/``before``/``after`` body
    # sanitisation above. Apply the field rules to them so at SENSITIVE they're
    # hashed with ``PII_HASH_SALT`` — and any operator ``EXTRA_*`` rule is
    # honoured — instead of stored raw. The mapping is keyed by the column name
    # with the semantic alias (``ip`` / ``user-agent``) attached, so a rule
    # keyed by *either* the DB column (``remote_addr`` / ``user_agent``) or the
    # alias matches; the alias also drives the default IP / user-agent hashing.
    field_scrub: Dict[str, str] = {}
    aliases: Dict[str, str] = {}
    if remote_addr:
        field_scrub["remote_addr"] = str(remote_addr)
        aliases["remote_addr"] = "ip"
    if user_agent:
        field_scrub["user_agent"] = str(user_agent)
        aliases["user_agent"] = "user-agent"
    if field_scrub:
        scrubbed = sanitize_query_params(
            field_scrub,
            pii_level,
            extra_drop=cfg.extra_drop_headers,
            extra_mask=cfg.extra_mask_fields,
            extra_hash=cfg.extra_hash_fields,
            hash_salt=cfg.pii_hash_salt,
            aliases=aliases,
        )
        if remote_addr:
            remote_addr = scrubbed.get("remote_addr")  # None if operator-dropped
        if user_agent:
            user_agent = scrubbed.get("user_agent")

    # A non-``dict`` mapping would skip every rule, so convert it. A ``dict`` subclass
    # must not be converted: ``dict(QueryDict)`` copies its internal value lists, while
    # the sanitizer reads ``.items()`` (last value per key).
    data = extra if isinstance(extra, dict) else dict(extra or {})
    sanitised_extra: Dict[str, Any] = dict(_sanitize(data))
    if before is not None:
        sanitised_extra["_before"] = _sanitize(before)
    if after is not None:
        sanitised_extra["_after"] = _sanitize(after)

    # Cut only now, after every mask / hash rule has seen the whole value.
    def _fit(column: str, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        max_length = AuditLog._meta.get_field(column).max_length
        return str(_storable(str(value)))[:max_length]

    entry: AuditLog = AuditLog.objects.create(
        actor=actor,
        action=action,
        object_type=obj.__class__.__name__ if obj else None,
        object_id=str(getattr(obj, "pk", None) or getattr(obj, "id", None) or "") or None,
        tenant_id=str(tenant_id) if tenant_id else None,
        trace_id=trace_id,
        remote_addr=_fit("remote_addr", remote_addr),
        user_agent=_fit("user_agent", user_agent),
        extra=_storable(sanitised_extra),
    )
    AUDIT_EVENTS.labels(tenant=guard_tenant_label(str(tenant_id) if tenant_id else None)).inc()
    logger.info(
        "audit_event",
        extra={
            "event": "audit_event",
            "action": action,
            "tenant_id": tenant_id,
            "trace_id": trace_id,
            "actor": getattr(actor, "id", None),
            "object": entry.object_type,
        },
    )
    return entry
