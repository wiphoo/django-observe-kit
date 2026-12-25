"""``init_redis()`` against real Redis servers (see docker/compose/integration.yml)."""

import pytest
import redis

pytestmark = pytest.mark.integration


def test_redis_service_is_counted(redis_port, redis_capture):
    redis_capture.start()
    client = redis.Redis(port=redis_port)
    client.set("smoke:key", "smoke-value")
    assert client.get("smoke:key") == b"smoke-value"
    assert redis_capture.total("SET") >= 1
    assert [s.name for s in redis_capture.spans()][:2] == ["SET", "GET"]
