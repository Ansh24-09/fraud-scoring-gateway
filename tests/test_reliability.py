"""Failure behaviour: outages, hostile input, retries and shutdown."""

import asyncio
import json
import socket
import threading
import time

import pytest
import redis
import redis.asyncio as aioredis
from fastapi.testclient import TestClient

from gateway.app import build_app
from gateway.breaker import State
from gateway.config import Settings
from gateway.features import Event, RedisFeatureStore
from gateway.ledger import Ledger
from tests.test_api import HAS_MODEL, txn

DEAD_REDIS = "redis://127.0.0.1:1/0"
TS = 1_767_300_000.0


def make_client(url, **kw):
    # Generous stage budgets, so a slow test machine doesn't cause fallbacks of its own.
    # The shared test transaction has a fixed, old ts; test_auth.py covers authentication and the age default.
    args = dict(
        redis_url=url,
        postgres_dsn=None,
        feature_budget_ms=200,
        model_budget_ms=100,
        idempotency_budget_ms=200,
        allow_anonymous=True,
        max_event_age_s=None,
    )
    args.update(kw)
    return TestClient(build_app(Settings(**args)), raise_server_exceptions=False)


@pytest.fixture
def client(redis_url):
    with make_client(redis_url) as c:
        yield c


def post(c, body, **headers):
    # json.dumps, unlike httpx, can send NaN and Infinity.
    return c.post("/v1/authorize", content=json.dumps(body), headers={"content-type": "application/json", **headers})


# --- Redis outages -----------------------------------------------------------


def test_redis_down_still_answers():
    with make_client(DEAD_REDIS) as c:
        r = post(c, txn("d1"))
        assert r.status_code == 200, r.text
        assert r.json()["path"] == "degraded"
        blocked = post(c, txn("d2", country="KP")).json()
        assert blocked["decision"] == "DECLINE" and blocked["path"] == "hard_rule"


def test_hung_redis_is_cut_off_by_the_budget():
    srv = socket.create_server(("127.0.0.1", 0))
    conns = []

    def accept():
        while True:
            try:
                conns.append(srv.accept()[0])  # accept, then never reply
            except OSError:
                return

    threading.Thread(target=accept, daemon=True).start()
    try:
        url = f"redis://127.0.0.1:{srv.getsockname()[1]}/0"
        with make_client(url, idempotency_budget_ms=20, feature_budget_ms=5) as c:
            t = time.perf_counter()
            r = post(c, txn("h1"))
            assert time.perf_counter() - t < 1.0
            assert r.status_code == 200 and r.json()["path"] == "degraded"
    finally:
        srv.close()
        for s in conns:
            s.close()


@pytest.mark.skipif(not HAS_MODEL, reason="run training first")
def test_idempotency_outage_does_not_disable_the_model(redis_url):
    with make_client(redis_url, idempotency_redis_url=DEAD_REDIS, breaker_min_calls=3) as c:
        paths = [post(c, txn(f"i{i}", card_id=f"c{i}")).json()["path"] for i in range(5)]
        assert paths == ["model"] * 5
        assert c.app.state.idem.breaker.state == State.open


def test_decision_is_returned_when_it_cannot_be_stored(client):
    async def fail(*_):
        raise redis.exceptions.ConnectionError("blip")

    client.app.state.idem.store.complete = fail
    r = post(client, txn("c1"))
    assert r.status_code == 200 and r.json()["decision"]


# --- Hostile or broken input -------------------------------------------------


@pytest.mark.parametrize("field", ["txn_id", "card_id", "merchant_id"])
@pytest.mark.parametrize("value", ["a|b", "a|-999999", "a\x00b", "a\n", "a b"])
def test_ids_with_unsafe_characters_are_rejected(client, field, value):
    assert post(client, txn(**{"i" if field == "txn_id" else field: value})).status_code == 422


@pytest.mark.parametrize("bad", [float("inf"), float("-inf"), float("nan"), TS * 1000, time.time() + 3600])
def test_bad_timestamp_is_rejected_and_history_survives(client, redis_url, bad):
    for i in range(3):
        post(client, txn(f"t{i}", ts=TS + i))
    r = redis.Redis.from_url(redis_url)
    before = r.zcard("v:m:m1:z"), r.zcard("v:{c1}:z")
    assert before == (3, 3)
    assert post(client, txn("bad", ts=bad)).status_code == 422
    assert (r.zcard("v:m:m1:z"), r.zcard("v:{c1}:z")) == before


def test_nan_amount_is_rejected(client):
    assert post(client, txn(amount=float("nan"))).status_code == 422


def test_old_events_can_be_rejected(redis_url):
    with make_client(redis_url, max_event_age_s=600) as c:
        assert post(c, txn("old")).status_code == 422
        assert post(c, txn("now", ts=time.time())).status_code == 200


def with_store(redis_url, fn, **kw):
    async def run():
        r = aioredis.from_url(redis_url, decode_responses=True)
        try:
            return await fn(RedisFeatureStore(r, **kw), r)
        finally:
            await r.aclose()

    return asyncio.run(run())


def event(txn_id, card="c1", merchant="m1", ts=TS, amount=10.0):
    return Event(txn_id, card, merchant, amount, 1, "IN", "IN", "pos", ts)


def test_already_corrupted_history_is_skipped(redis_url):
    async def fn(store, r):
        await r.zadd("v:{c1}:z", {"a|b|10.00|m1": TS - 5})
        await store.observe(event("t1", ts=TS - 1))
        return await store.observe(event("t2"))

    agg = with_store(redis_url, fn)
    assert agg.card_cnt_1h == 1 and agg.card_sum_1h == 10.0


def test_clock_skew_does_not_trim_live_history(redis_url):
    async def fn(store, r):
        await store.observe(event("t1", card="a", ts=TS))
        await store.observe(event("t2", card="b", ts=TS + 3600 + 200))  # a clock 200 s ahead, one hour later
        return await store.observe(event("t3", card="c", ts=TS + 3500))

    assert with_store(redis_url, fn, trim_slack_s=300).merch_cnt_1h == 1


# --- Retries -----------------------------------------------------------------


def test_new_idempotency_key_does_not_rescore_a_transaction(client):
    first = post(client, txn("same"), **{"idempotency-key": "A"}).json()
    again = post(client, txn("same"), **{"idempotency-key": "B"}).json()
    assert first["replayed"] is False and again["replayed"] is True
    assert again["score"] == first["score"]
    assert post(client, txn("same", amount=9000.0), **{"idempotency-key": "C"}).status_code == 422


def test_idempotency_key_cannot_cover_two_transactions(client):
    assert post(client, txn("k1"), **{"idempotency-key": "K"}).status_code == 200
    assert post(client, txn("k2"), **{"idempotency-key": "K"}).status_code == 422


def test_rescoring_a_transaction_does_not_count_itself(redis_url):
    async def fn(store, r):
        await store.observe(event("t0", merchant="m0", ts=TS - 30))
        return await store.observe(event("t1")), await store.observe(event("t1"))

    first, second = with_store(redis_url, fn)
    assert second == first
    assert first.card_cnt_1m == 1 and first.merch_cnt_1h == 0 and first.is_new_merchant


# --- Breaker recovery --------------------------------------------------------


def test_unexpected_feature_error_degrades_and_breaker_recovers(redis_url):
    with make_client(redis_url, breaker_cooldown_s=0.05) as c:
        pipeline = c.app.state.pipeline
        real = pipeline.store.row

        async def broken(ev):
            raise ValueError("unexpected")

        pipeline.store.row = broken
        b = pipeline.feature_breaker
        b._trip(b._clock())
        time.sleep(0.06)
        for i in range(4):
            r = post(c, txn(f"x{i}"))
            assert r.status_code == 200 and r.json()["path"] == "degraded"
        pipeline.store.row = real
        time.sleep(0.06)
        for i in range(3):
            post(c, txn(f"y{i}", card_id=f"y{i}"))
        assert b.state == State.closed


def test_zero_threshold_override_is_honoured(redis_url):
    with make_client(redis_url, review_threshold=0.0, decline_threshold=1.0) as c:
        p = c.app.state.pipeline
        assert (p.decline_threshold, p.review_threshold) == (1.0, 0.0)


# --- Ledger ------------------------------------------------------------------


class SlowLedger(Ledger):
    """Writes block for ``delay`` seconds, or fail when ``error`` is set."""

    def __init__(self, delay=0.0, error=None, **kw):
        super().__init__(**kw)
        self.rows, self.delay, self.error = [], delay, error

    async def _write(self, items):
        await asyncio.sleep(self.delay)
        if self.error:
            raise self.error
        self.rows.extend(items)
        return len(items)


def spilled(path):
    return [json.loads(line)["n"] for line in path.read_text().splitlines()] if path.exists() else []


def test_ledger_survives_an_unwritable_spill_file(tmp_path):
    async def run():
        lg = SlowLedger(error=OSError("postgres down"), spill=tmp_path / "missing" / "s.jsonl", maxsize=5)
        await lg.start()
        lg.record({"n": 0})
        await asyncio.sleep(0.1)
        for n in range(1, 20):
            lg.record({"n": n})  # overfills the queue; must never raise into a request
        await asyncio.sleep(0.1)
        lg.error = None
        lg.record({"n": 99})
        await lg.close()
        return lg.rows

    assert {"n": 99} in asyncio.run(run())


def test_shutdown_waits_for_the_batch_being_written(tmp_path):
    spill = tmp_path / "s.jsonl"

    async def run():
        lg = SlowLedger(delay=0.3, spill=spill)
        await lg.start()
        for n in range(300):
            lg.record({"n": n})
        await asyncio.sleep(0.05)
        await lg.close()
        return [r["n"] for r in lg.rows]

    assert sorted(asyncio.run(run()) + spilled(spill)) == list(range(300))


def test_shutdown_spills_what_postgres_never_took(tmp_path):
    spill = tmp_path / "s.jsonl"

    async def run():
        lg = SlowLedger(delay=60, spill=spill, batch=100)
        await lg.start()
        for n in range(300):
            lg.record({"n": n})
        await asyncio.sleep(0.05)
        await lg.close(timeout=0.1)

    asyncio.run(run())
    assert sorted(spilled(spill)) == list(range(300))


def test_hung_postgres_write_times_out_and_spills(tmp_path):
    spill = tmp_path / "s.jsonl"

    async def run():
        lg = SlowLedger(delay=60, spill=spill, batch=10, write_timeout_s=0.1)
        await lg.start()
        for n in range(50):
            lg.record({"n": n})
        await asyncio.sleep(0.4)
        lg.delay = 0
        lg.record({"n": 50})
        await lg.close()
        return [r["n"] for r in lg.rows]

    assert asyncio.run(run()) == [50]
    assert sorted(spilled(spill)) == list(range(50))


# --- Redis connections -------------------------------------------------------


def test_a_late_redis_reply_does_not_cost_the_connection(redis_url):
    """Cancelling a late call drops its connection, so the next request pays for a new one and is late too."""
    r = redis.Redis.from_url(redis_url)
    with make_client(redis_url, idempotency_redis_url=DEAD_REDIS, feature_budget_ms=30) as c:
        assert post(c, txn("w1")).json()["path"] != "degraded"
        opened = r.info("stats")["total_connections_received"]
        r.client_pause(150)
        assert post(c, txn("w2")).json()["path"] == "degraded"
        time.sleep(0.3)
        assert post(c, txn("w3")).json()["path"] != "degraded"
        assert r.info("stats")["total_connections_received"] == opened


def test_startup_opens_connections_and_loads_the_script(redis_url):
    r = redis.Redis.from_url(redis_url)
    r.script_flush()
    before = r.info("clients")["connected_clients"]
    with make_client(redis_url) as c:
        assert r.info("clients")["connected_clients"] >= before + 2
        assert r.script_exists(c.app.state.pipeline.store._script.sha) == [True]


def test_startup_does_not_wait_for_a_dead_redis():
    t = time.perf_counter()
    with make_client(DEAD_REDIS) as c:
        assert c.get("/healthz").status_code == 200
    assert time.perf_counter() - t < 3
