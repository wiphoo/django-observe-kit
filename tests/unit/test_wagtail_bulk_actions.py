"""Audit rows and metrics for Wagtail page actions, run against a real Wagtail admin.

A subprocess is used because Wagtail's apps are not in the shared test settings.
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

pytestmark = pytest.mark.skipif(
    not importlib.util.find_spec("wagtail"), reason="wagtail not installed"
)

SCRIPT = """
import json
from datetime import timedelta

import django
from django.conf import settings

settings.configure(
    SECRET_KEY="x", ROOT_URLCONF=__name__, STATIC_URL="/static/", ALLOWED_HOSTS=["*"],
    DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}},
    INSTALLED_APPS=[
        "django.contrib.auth", "django.contrib.contenttypes", "django.contrib.sessions",
        "django.contrib.messages", "django.contrib.staticfiles", "wagtail.users",
        "wagtail.images", "wagtail.documents", "wagtail.admin", "wagtail", "taggit",
        "modelsearch", "django_tasks", "observe_kit", "observe_kit.audit",
        "observe_kit.wagtail_integration",
    ],
    TEMPLATES=[{
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "APP_DIRS": True,
        "OPTIONS": {"context_processors": [
            "django.template.context_processors.request",
            "django.contrib.auth.context_processors.auth",
            "django.contrib.messages.context_processors.messages",
        ]},
    }],
    MIDDLEWARE=[
        "django.contrib.sessions.middleware.SessionMiddleware",
        "django.contrib.auth.middleware.AuthenticationMiddleware",
        "django.contrib.messages.middleware.MessageMiddleware",
    ],
    WAGTAILADMIN_BASE_URL="http://testserver",
)
django.setup()

from django.contrib.auth.models import User
from django.core.management import call_command
from django.db import connection
from django.test import Client
from django.urls import include, path
from django.utils import timezone
from prometheus_client import REGISTRY
from wagtail.admin import urls
from wagtail.models import Page

from observe_kit.audit.models import AuditLog

urlpatterns = [path("admin/", include(urls))]
call_command("migrate", verbosity=0)
client = Client()
client.force_login(User.objects.create_superuser("editor", "e@example.com", "pw"))
root = Page.objects.get(depth=1)
METRICS = {"publish": "published", "unpublish": "unpublished", "delete": "deleted"}


class TopPage(Page):
    class Meta:
        app_label = "observe_kit"


class ChildPage(Page):
    class Meta:
        app_label = "observe_kit"


with connection.schema_editor() as editor:
    editor.create_model(TopPage)
    editor.create_model(ChildPage)


def make(parent, slug, live, cls=Page):
    parent = Page.objects.get(pk=parent.pk)
    return parent.add_child(instance=cls(title=slug, slug=slug, live=live))


def counts():
    return {
        action: REGISTRY.get_sample_value(f"wagtail_pages_{past}_total", {"tenant": "unknown"}) or 0
        for action, past in METRICS.items()
    }


def run(url, data, pages):
    AuditLog.objects.all()._raw_delete("default")
    before = counts()
    status = client.post(url, data).status_code
    rows = sorted(AuditLog.objects.values_list("action", "object_id"))
    metrics = {action: value - before[action] for action, value in counts().items()}
    return {"status": status, "rows": rows, "metrics": metrics, "pages": pages}


def tree(key, live):
    top = make(root, f"{key}-top", live)
    return {"top": top, "child": make(top, f"{key}-child", live)}


def ids(pages):
    return {name: page.pk for name, page in pages.items()}


def bulk(key, action, pages, selected, descendants):
    query = "".join(f"id={pages[name].pk}&" for name in selected)
    url = f"/admin/bulk/wagtailcore/page/{action}/?{query}next=/admin/"
    data = {"include_descendants": "on"} if descendants else {}
    results[key] = run(url, data, ids(pages))


def single(key, action, pages, data):
    results[key] = run(f"/admin/pages/{pages['top'].pk}/{action}/", data, ids(pages))


def add_alias(pages, key):
    holder = make(root, f"{key}-holder", True)
    source = Page.objects.get(pk=pages["child"].pk)
    pages["alias"] = source.create_alias(parent=holder, update_slug=f"{key}-alias")


results = {}
for action in METRICS:
    for descendants in (False, True):
        key = f"{action}-{descendants}"
        live = action != "publish"
        pages = tree(key, live)
        pages["other"] = make(root, f"{key}-other", live)
        bulk(key, action, pages, ["top", "other"], descendants)

for descendants in (False, True):
    key = f"scheduled-{descendants}"
    pages = tree(key, False)
    child = Page.objects.get(pk=pages["child"].pk)
    child.go_live_at = timezone.now() + timedelta(days=1)
    child.save_revision()
    bulk(key, "publish", pages, ["top"], descendants)

for action in ("unpublish", "delete"):
    for mode in ("bulk", "single"):
        key = f"alias-{mode}-{action}"
        pages = tree(key, True)
        add_alias(pages, key)
        if mode == "bulk":
            bulk(key, action, pages, ["top"], True)
        else:
            single(key, action, pages, {"include_descendants": "on"})

for mode in ("bulk", "single"):
    for action in ("unpublish", "delete"):
        key = f"typed-{mode}-{action}"
        top = make(root, f"{key}-top", True, TopPage)
        pages = {"top": top, "child": make(top, f"{key}-child", True, ChildPage)}
        add_alias(pages, key)
        again = make(root, f"{key}-again", True)
        source = Page.objects.get(pk=pages["alias"].pk).specific
        pages["alias2"] = source.create_alias(parent=again, update_slug=f"{key}-alias2")
        if mode == "bulk":
            bulk(key, action, pages, ["top"], True)
        else:
            single(key, action, pages, {"include_descendants": "on"})

pages = tree("single-only", True)
single("single-unpublish-only", "unpublish", pages, {})
pages = {"top": make(root, "single-leaf", True)}
single("single-leaf-delete", "delete", pages, {})
print(json.dumps(results))
"""


@pytest.fixture(scope="module")
def results() -> dict[str, Any]:
    done = subprocess.run(
        [sys.executable, "-c", SCRIPT], capture_output=True, text=True, timeout=120
    )
    assert done.returncode == 0, done.stderr
    parsed: dict[str, Any] = json.loads(done.stdout.splitlines()[-1])
    return parsed


ALL = ["top", "child", "other"]
TREE = ["top", "child"]


@pytest.mark.parametrize(
    ("key", "expected"),
    [
        ("publish-False", {"publish": ["top", "other"]}),
        ("publish-True", {"publish": ALL}),
        ("unpublish-False", {"unpublish": ["top", "other"]}),
        ("unpublish-True", {"unpublish": ALL}),
        # Deleting a page always deletes its descendants.
        ("delete-False", {"delete": ALL}),
        ("delete-True", {"delete": ALL}),
        ("scheduled-False", {"publish": ["top"]}),
        ("scheduled-True", {"publish": TREE}),
        # An alias elsewhere is unpublished along with its source page.
        ("alias-bulk-unpublish", {"unpublish": [*TREE, "alias"]}),
        ("alias-single-unpublish", {"unpublish": [*TREE, "alias"]}),
        ("alias-bulk-delete", {"delete": TREE, "unpublish": ["alias"]}),
        ("alias-single-delete", {"delete": TREE, "unpublish": ["alias"]}),
        # Pages of different types, and an alias of an alias.
        *[
            (f"typed-{mode}-unpublish", {"unpublish": [*TREE, "alias", "alias2"]})
            for mode in ("bulk", "single")
        ],
        *[
            (f"typed-{mode}-delete", {"delete": TREE, "unpublish": ["alias", "alias2"]})
            for mode in ("bulk", "single")
        ],
        ("single-unpublish-only", {"unpublish": ["top"]}),
        ("single-leaf-delete", {"delete": ["top"]}),
    ],
)
def test_one_audit_row_and_count_per_affected_page(
    results: dict[str, Any], key: str, expected: dict[str, list[str]]
) -> None:
    result = results[key]
    rows = [[action, str(result["pages"][n])] for action, names in expected.items() for n in names]
    assert result["status"] == 302
    assert result["rows"] == sorted(rows)
    for action, count in result["metrics"].items():
        assert count == len(expected.get(action, []))


def test_no_count_when_the_audit_write_fails() -> None:
    from observe_kit.wagtail_integration import wagtail_hooks

    with patch.object(wagtail_hooks, "audit", side_effect=RuntimeError):
        with patch.object(wagtail_hooks, "WAGTAIL_PUBLISHED") as counter:
            with pytest.raises(RuntimeError):
                wagtail_hooks.audit_publish_page(MagicMock(), MagicMock())
    counter.labels.assert_not_called()


@pytest.mark.parametrize("action", ["publish", "unpublish"])
def test_subtree_is_not_read_without_descendants(action: str) -> None:
    from observe_kit.wagtail_integration import wagtail_hooks

    model = MagicMock()
    wagtail_hooks._candidates(action, [MagicMock(pk=1)], model, descendants=False)
    model.objects.descendant_of.assert_not_called()
