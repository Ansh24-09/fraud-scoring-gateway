import os

import pytest
import redis

TEST_REDIS = os.getenv("TEST_REDIS_URL", "redis://localhost:6379/15")


@pytest.fixture
def redis_url():
    r = redis.Redis.from_url(TEST_REDIS)
    try:
        r.ping()
    except redis.exceptions.ConnectionError:
        pytest.skip("Redis not running")
    r.flushdb()
    yield TEST_REDIS
    r.flushdb()
