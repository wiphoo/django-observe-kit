from __future__ import annotations

import importlib.util
import logging
from typing import TYPE_CHECKING, Any

from django.db.models import Q
from opentelemetry import trace

from ..audit import audit
from ..context import get_request_context
from ..metrics import WAGTAIL_DELETED, WAGTAIL_PUBLISHED, WAGTAIL_UNPUBLISHED, guard_tenant_label
from ..otel.config import enrich_span
from ..otel.sanitize import record_context_exit_exception, scrub_span_text

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from django.http import HttpRequest

if importlib.util.find_spec("wagtail"):
    from wagtail import hooks

    tracer = trace.get_tracer(__name__)

    def _with_span(name: str, func: Any) -> Any:
        def wrapper(page: Any, request: HttpRequest, **kwargs: Any) -> Any:
            # The SDK must not record exceptions itself: it would do so raw.
            with tracer.start_as_current_span(
                scrub_span_text(name), record_exception=False, set_status_on_exception=False
            ) as span:
                try:
                    enrich_span(span)
                    return func(page, request, span=span, **kwargs)
                except Exception as exc:
                    if span.is_recording():
                        record_context_exit_exception(span, exc)
                    raise

        return wrapper

    def _record(request: HttpRequest, page: Any, action: str, counter: Any) -> None:
        context = get_request_context()
        # Metric label must be cardinality-capped; log field keeps the raw
        # tenant so logs remain useful even after the cap is exhausted.
        counter.labels(guard_tenant_label(context.tenant_id)).inc()
        audit(actor=getattr(request, "user", None), action=action, obj=page, request=request)
        event = f"wagtail_{action}"
        logger.info(event, extra={"event": event, "page": page.id, "tenant_id": context.tenant_id})

    @hooks.register("after_publish_page")  # type: ignore[untyped-decorator]
    def audit_publish_page(request: HttpRequest, page: Any) -> None:
        _record(request, page, "publish", WAGTAIL_PUBLISHED)

    @hooks.register("after_unpublish_page")  # type: ignore[untyped-decorator]
    def audit_unpublish_page(request: HttpRequest, page: Any) -> None:
        _record(request, page, "unpublish", WAGTAIL_UNPUBLISHED)

    @hooks.register("after_delete_page")  # type: ignore[untyped-decorator]
    def audit_delete_page(request: HttpRequest, page: Any) -> None:
        _record(request, page, "delete", WAGTAIL_DELETED)

    # Bulk actions do not run the per-page hooks above. Their hooks receive only the
    # selected pages, so note which pages could change, then record those that did.
    def _is_page_bulk_action(action_type: str, action: Any) -> bool:
        from wagtail.admin.views.pages.bulk_actions.page_bulk_action import PageBulkAction

        return action_type in ("publish", "unpublish", "delete") and isinstance(
            action, PageBulkAction
        )

    def _candidates(action_type: str, pages: list[Any], model: Any) -> dict[int, Any]:
        found: dict[int, Any] = {}
        for page in pages:
            tree = model.objects.descendant_of(page, inclusive=True)
            if action_type == "unpublish":
                tree = tree.filter(live=True)
            elif action_type == "publish":
                tree = tree.filter(Q(live=False) | Q(pk=page.pk))
            found.update((match.pk, match) for match in tree.specific())
        return found

    def _changed(action_type: str, pages: list[Any], action: Any) -> list[Any]:
        before: dict[int, Any] = action.observe_kit_candidates
        now = action.model.objects.filter(pk__in=list(before))
        if action_type == "delete":
            kept = set(now.values_list("pk", flat=True))
            return [page for pk, page in before.items() if pk not in kept]
        changed = set(now.filter(live=action_type == "publish").values_list("pk", flat=True))
        if action_type == "publish":
            # A selected page counts even if its publication is only scheduled.
            changed.update(page.pk for page in pages)
        return [page for pk, page in before.items() if pk in changed]

    @hooks.register("before_bulk_action")  # type: ignore[untyped-decorator]
    def collect_bulk_pages(
        request: HttpRequest, action_type: str, objects: list[Any], action: Any
    ) -> None:
        if _is_page_bulk_action(action_type, action):
            action.observe_kit_candidates = _candidates(action_type, objects, action.model)

    @hooks.register("after_bulk_action")  # type: ignore[untyped-decorator]
    def audit_bulk_pages(
        request: HttpRequest, action_type: str, objects: list[Any], action: Any
    ) -> None:
        if not _is_page_bulk_action(action_type, action):
            return
        counter = {
            "publish": WAGTAIL_PUBLISHED,
            "unpublish": WAGTAIL_UNPUBLISHED,
            "delete": WAGTAIL_DELETED,
        }[action_type]
        for page in _changed(action_type, objects, action):
            _record(request, page, action_type, counter)
