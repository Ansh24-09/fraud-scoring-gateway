"""Ways to hide from the velocity checks, or to break them for everyone."""

import asyncio
import time

import pytest
import redis
import redis.asyncio as aioredis

from gateway.features import CARD_HISTORY, Event, RedisFeatureStore
from tests.test_api import txn
from tests.test_reliability import TS, make_client, post


def features(c):
    rows, deadline = c.app.state.pipeline.ledger.rows, time.time() + 2
    while c.app.state.pipeline.ledger._q.qsize() and time.time() < deadline:
        time.sleep(0.01)
    time.sleep(0.05)
    return [r["features"] for r in rows]


def observe(url, events, live=True):
    async def go():
        r = aioredis.from_url(url, decode_responses=True)
        store = RedisFeatureStore(r, live=live)
        try:
            return [await store.observe(e) for e in events]
        finally:
            await r.aclose()

    return asyncio.run(go())


def event(i, ts, card="c1", merchant="m1"):
    return Event(f"shop/t{i}", card, merchant, 10.0, 1, "IN", "IN", "pos", ts)


@pytest.mark.parametrize("offsets", [[0, -1, -2, -3, -4], [250, 0, -250, 100, -290]], ids=["falling", "jumping"])
def test_the_callers_clock_cannot_hide_earlier_transactions(redis_url, offsets):
    now = time.time()
    with make_client(redis_url, max_event_age_s=300) as c:
        for i, offset in enumerate(offsets):
            assert post(c, txn(f"t{i}", ts=now + offset)).status_code == 200
        seen = features(c)
        assert [f["card_cnt_1m"] for f in seen] == [0, 1, 2, 3, 4]
        assert [f["merch_cnt_1h"] for f in seen] == [0, 1, 2, 3, 4]
        assert all(f["secs_since_last"] >= 0 for f in seen)
        assert [r["ts"] for r in c.app.state.pipeline.ledger.rows] == [now + o for o in offsets]  # audited as sent


def test_the_velocity_cap_holds_against_falling_timestamps(redis_url):
    now = time.time()
    with make_client(redis_url, max_event_age_s=300, hard_velocity_1m=5) as c:
        out = [post(c, txn(f"t{i}", ts=now - i)).json() for i in range(6)]
        assert "velocity_hard_limit" in out[-1]["reasons"] and out[-1]["decision"] == "DECLINE"


def test_replaying_old_data_still_uses_its_own_time(redis_url):
    with make_client(redis_url, max_event_age_s=None) as c:
        for i, ts in enumerate((TS, TS + 7200)):
            post(c, txn(f"t{i}", ts=ts))
        assert [f["card_cnt_1h"] for f in features(c)] == [0, 0]
        assert features(c)[1]["card_cnt_24h"] == 1


def test_requests_that_reach_redis_out_of_order_still_count(redis_url):
    """Two workers can read the clock in one order and reach Redis in the other."""
    first, second = observe(redis_url, [event(1, TS + 0.01), event(2, TS)])
    assert (second.card_cnt_1m, second.merch_cnt_1h) == (1, 1)


def test_one_busy_card_cannot_slow_redis_down(redis_url):
    r = redis.Redis.from_url(redis_url)
    now = time.time()
    r.zadd("v:{c1}:z", {f"shop/x{i}|1.00|m1": now - 50 + i / 1000 for i in range(20_000)})
    (agg,) = observe(redis_url, [event(1, now)])
    assert agg.card_cnt_1m == agg.card_cnt_24h == CARD_HISTORY  # far beyond every threshold
    assert r.zcard("v:{c1}:z") == CARD_HISTORY + 1
    assert r.zscore("v:{c1}:z", "shop/x19999|1.00|m1")  # the newest ones are kept


def test_a_full_redis_refuses_the_script_instead_of_growing(redis_url):
    r = redis.Redis.from_url(redis_url)
    old = r.config_get("maxmemory", "maxmemory-policy")
    try:
        r.config_set("maxmemory-policy", "noeviction")
        r.config_set("maxmemory", 1)
        with pytest.raises(redis.exceptions.ResponseError, match="maxmemory|OOM"):
            observe(redis_url, [event(1, time.time())])
        with make_client(redis_url, idempotency_redis_url="redis://127.0.0.1:1/0") as c:
            assert post(c, txn("t")).json()["path"] == "degraded"
    finally:
        for k, v in old.items():
            r.config_set(k, v)
