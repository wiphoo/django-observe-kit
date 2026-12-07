"""Audit rows and metrics for Wagtail page actions, run against a real Wagtail admin.

A subprocess is used because Wagtail's apps are not in the shared test settings.
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from typing import Any

import pytest

pytestmark = pytest.mark.skipif(
    not importlib.util.find_spec("wagtail"), reason="wagtail not installed"
)

SCRIPT = """
import json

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
from django.test import Client
from django.urls import include, path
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


def make(parent, slug, live):
    parent = Page.objects.get(pk=parent.pk)
    return parent.add_child(instance=Page(title=slug, slug=slug, live=live))


def count(action):
    name = f"wagtail_pages_{METRICS[action]}_total"
    return REGISTRY.get_sample_value(name, {"tenant": "unknown"}) or 0


def run(action, url, data, pages):
    AuditLog.objects.all()._raw_delete("default")
    before = count(action)
    status = client.post(url, data).status_code
    rows = sorted(AuditLog.objects.values_list("action", "object_id"))
    return {"status": status, "rows": rows, "metric": count(action) - before, "pages": pages}


results = {}
for action in METRICS:
    live = action != "publish"
    for descendants in (False, True):
        key = f"{action}-{descendants}"
        top = make(root, f"{key}-top", live)
        child = make(top, f"{key}-child", live)
        other = make(root, f"{key}-other", live)
        data = {"include_descendants": "on"} if descendants else {}
        url = f"/admin/bulk/wagtailcore/page/{action}/?id={top.pk}&id={other.pk}&next=/admin/"
        pages = {"top": top.pk, "child": child.pk, "other": other.pk}
        results[key] = run(action, url, data, pages)

single = make(root, "single", True)
results["single"] = run("delete", f"/admin/pages/{single.pk}/delete/", {}, {"top": single.pk})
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


@pytest.mark.parametrize(
    ("key", "action", "affected"),
    [
        ("publish-False", "publish", ["top", "other"]),
        ("publish-True", "publish", ["top", "child", "other"]),
        ("unpublish-False", "unpublish", ["top", "other"]),
        ("unpublish-True", "unpublish", ["top", "child", "other"]),
        # Deleting a page always deletes its descendants.
        ("delete-False", "delete", ["top", "child", "other"]),
        ("delete-True", "delete", ["top", "child", "other"]),
        ("single", "delete", ["top"]),
    ],
)
def test_one_audit_row_and_count_per_affected_page(
    results: dict[str, Any], key: str, action: str, affected: list[str]
) -> None:
    result = results[key]
    expected = sorted([action, str(result["pages"][name])] for name in affected)
    assert result["status"] == 302
    assert result["rows"] == expected
    assert result["metric"] == len(affected)
