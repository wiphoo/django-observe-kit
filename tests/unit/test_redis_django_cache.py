import fakeredis
import pytest
from django.core.cache import caches
from django.test import override_settings
from prometheus_client import REGISTRY

from observe_kit.redis_integration import _reset_for_tests, init_redis

CACHES = {
    "default": {
        "BACKEND": "django.core.cache.backends.redis.RedisCache",
        "LOCATION": "redis://localhost:6379",
        "OPTIONS": {"connection_class": fakeredis.FakeConnection},
    }
}


@pytest.fixture(autouse=True)
def _clean():
    _reset_for_tests()
    yield
    _reset_for_tests()


def _total(command):
    labels = {"command": command, "status": "ok"}
    return REGISTRY.get_sample_value("redis_commands_total", labels) or 0.0


def test_django_redis_cache_is_counted():
    init_redis()
    with override_settings(CACHES=CACHES):
        cache = caches["default"]
        sets, gets = _total("SET"), _total("GET")
        cache.set("k", 1)
        assert cache.get("k") == 1
    assert _total("SET") == sets + 1
    assert _total("GET") == gets + 1
