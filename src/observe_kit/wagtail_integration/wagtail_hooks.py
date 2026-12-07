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

    _ACTIONS = ("publish", "unpublish", "delete")

    def _record(request: HttpRequest, page: Any, action: str) -> None:
        context = get_request_context()
        audit(actor=getattr(request, "user", None), action=action, obj=page, request=request)
        # Metric label must be cardinality-capped; log field keeps the raw
        # tenant so logs remain useful even after the cap is exhausted.
        counters = {
            "publish": WAGTAIL_PUBLISHED,
            "unpublish": WAGTAIL_UNPUBLISHED,
            "delete": WAGTAIL_DELETED,
        }
        counters[action].labels(guard_tenant_label(context.tenant_id)).inc()
        event = f"wagtail_{action}"
        logger.info(event, extra={"event": event, "page": page.id, "tenant_id": context.tenant_id})

    # The "after" hooks receive only the selected pages. The "before" hooks note which
    # pages could change, so that the "after" hooks can record those that did.
    def _candidates(
        action_type: str, pages: list[Any], model: Any, descendants: bool
    ) -> dict[int, Any]:
        found: dict[int, Any] = {}
        for page in pages:
            if action_type == "delete" or descendants:
                tree = model.objects.descendant_of(page, inclusive=True)
            else:
                tree = model.objects.filter(pk=page.pk)
            if action_type == "unpublish":
                tree = tree.filter(live=True)
            elif action_type == "publish":
                tree = tree.filter(Q(live=False) | Q(pk=page.pk))
            found.update((match.pk, match) for match in tree.defer_streamfields().specific())
        if action_type != "publish":
            _add_live_aliases(found, model)
        return found

    def _add_live_aliases(found: dict[int, Any], model: Any) -> None:
        """Unpublishing or deleting a page also unpublishes its aliases, wherever they are."""
        sources = list(found)
        while sources:
            aliases = model.objects.filter(alias_of_id__in=sources, live=True)
            new = aliases.exclude(pk__in=list(found)).defer_streamfields().specific()
            sources = []
            for alias in new:
                found[alias.pk] = alias
                sources.append(alias.pk)

    def _snapshot(
        action_type: str, pages: list[Any], model: Any, descendants: bool
    ) -> tuple[dict[int, Any], int]:
        from wagtail.models import PageLogEntry

        last_log = PageLogEntry.objects.order_by("-pk").values_list("pk", flat=True).first()
        return _candidates(action_type, pages, model, descendants), last_log or 0

    def _scheduled(pks: list[int], last_log: int) -> set[int]:
        from wagtail.models import PageLogEntry

        entries = PageLogEntry.objects.filter(
            pk__gt=last_log, page_id__in=pks, action="wagtail.publish.schedule"
        )
        return set(entries.values_list("page_id", flat=True))

    def _changed(
        action_type: str, snapshot: tuple[dict[int, Any], int], model: Any, selected: set[int]
    ) -> list[tuple[str, Any]]:
        before, last_log = snapshot
        live = dict(model.objects.filter(pk__in=list(before)).values_list("pk", "live"))
        if action_type == "publish":
            # A page counts if it went live or was scheduled; a selected one always does.
            done = selected | _scheduled(list(before), last_log)
            done.update(pk for pk, is_live in live.items() if is_live)
            return [("publish", page) for pk, page in before.items() if pk in done]
        changed = []
        for pk, page in before.items():
            if action_type == "delete" and pk not in live:
                changed.append(("delete", page))
            elif page.live and live.get(pk) is False:
                changed.append(("unpublish", page))
        return changed

    def _record_single(request: HttpRequest, page: Any, action_type: str) -> None:
        _record(request, page, action_type)
        snapshot = getattr(request, "observe_kit_snapshot", None)
        if not isinstance(snapshot, tuple):
            return
        from wagtail.models import Page

        # The base model: type(page) would only find pages of that one type.
        for action, other in _changed(action_type, snapshot, Page, set()):
            if other.pk != page.pk:
                _record(request, other, action)

    @hooks.register("before_unpublish_page")  # type: ignore[untyped-decorator]
    def collect_unpublish_pages(request: HttpRequest, page: Any) -> None:
        from wagtail.models import Page

        descendants = bool(request.POST.get("include_descendants"))
        snapshot = _snapshot("unpublish", [page], Page, descendants)
        request.observe_kit_snapshot = snapshot

    @hooks.register("before_delete_page")  # type: ignore[untyped-decorator]
    def collect_delete_pages(request: HttpRequest, page: Any) -> None:
        from wagtail.models import Page

        # This hook also runs when the confirmation form is only being shown.
        if request.method == "POST":
            snapshot = _snapshot("delete", [page], Page, True)
            request.observe_kit_snapshot = snapshot

    @hooks.register("after_publish_page")  # type: ignore[untyped-decorator]
    def audit_publish_page(request: HttpRequest, page: Any) -> None:
        _record(request, page, "publish")

    @hooks.register("after_unpublish_page")  # type: ignore[untyped-decorator]
    def audit_unpublish_page(request: HttpRequest, page: Any) -> None:
        _record_single(request, page, "unpublish")

    @hooks.register("after_delete_page")  # type: ignore[untyped-decorator]
    def audit_delete_page(request: HttpRequest, page: Any) -> None:
        _record_single(request, page, "delete")

    def _is_page_bulk_action(action_type: str, action: Any) -> bool:
        from wagtail.admin.views.pages.bulk_actions.page_bulk_action import PageBulkAction

        return action_type in _ACTIONS and isinstance(action, PageBulkAction)

    @hooks.register("before_bulk_action")  # type: ignore[untyped-decorator]
    def collect_bulk_pages(
        request: HttpRequest, action_type: str, objects: list[Any], action: Any
    ) -> None:
        if _is_page_bulk_action(action_type, action):
            descendants = bool(action.cleaned_form.cleaned_data.get("include_descendants"))
            action.observe_kit_snapshot = _snapshot(action_type, objects, action.model, descendants)

    @hooks.register("after_bulk_action")  # type: ignore[untyped-decorator]
    def audit_bulk_pages(
        request: HttpRequest, action_type: str, objects: list[Any], action: Any
    ) -> None:
        if not _is_page_bulk_action(action_type, action):
            return
        selected = {page.pk for page in objects}
        snapshot = action.observe_kit_snapshot
        for done, page in _changed(action_type, snapshot, action.model, selected):
            _record(request, page, done)
