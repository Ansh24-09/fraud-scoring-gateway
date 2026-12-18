"""Online (Redis Lua) and offline (Python) features must agree exactly.

If they drift, the model is served inputs it never saw in training.
"""

import asyncio

import numpy as np
import redis.asyncio as aioredis

from gateway.features import FEATURE_NAMES, Event, RedisFeatureStore, ReferenceFeatureState
from training.simulate import simulate


def _events(n_cards=400, days=3):
    rows = simulate(n_cards=n_cards, n_merchants=80, days=days, seed=3)
    return [
        Event(
            r["txn_id"],
            r["card_id"],
            r["merchant_id"],
            r["amount"],
            r["mcc"],
            r["country"],
            r["card_country"],
            r["channel"],
            r["ts"],
        )
        for r in rows
    ]


def test_redis_matches_reference(redis_url):
    events = _events()
    assert len(events) > 1000
    ref = ReferenceFeatureState()
    expected = np.stack([ref.row(e) for e in events])

    async def run():
        r = aioredis.from_url(redis_url, decode_responses=True)
        store = RedisFeatureStore(r)
        out = [await store.row(e) for e in events]
        await r.aclose()
        return np.stack(out)

    got = asyncio.run(run())
    for j, name in enumerate(FEATURE_NAMES):
        np.testing.assert_allclose(got[:, j], expected[:, j], rtol=1e-5, atol=1e-2, err_msg=name)
    # The data must actually exercise the windows, or the test proves nothing.
    assert expected[:, FEATURE_NAMES.index("card_cnt_1m")].max() >= 3
    assert expected[:, FEATURE_NAMES.index("merch_cnt_1h")].max() >= 5


def test_retry_does_not_double_count(redis_url):
    async def run():
        r = aioredis.from_url(redis_url, decode_responses=True)
        store = RedisFeatureStore(r)
        e1 = Event("t1", "c1", "m1", 10.0, 1, "IN", "IN", "pos", 1000.0)
        e2 = Event("t2", "c1", "m2", 20.0, 1, "IN", "IN", "pos", 1010.0)
        await store.observe(e1)
        await store.observe(e1)  # network retry of the same transaction
        agg = await store.observe(e2)
        await r.aclose()
        return agg

    agg = asyncio.run(run())
    assert agg.card_cnt_1h == 1
    assert agg.card_sum_1h == 10.0
