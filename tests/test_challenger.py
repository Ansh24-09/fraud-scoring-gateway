"""The challenger model: scored next to the live one, and never able to affect it."""

import asyncio
import json
import os
import shutil
import time

import asyncpg
import numpy as np
import pytest

from gateway import challenger as ch
from gateway import metrics
from gateway.challenger import Challenger
from gateway.config import ROOT
from tests.test_api import HAS_MODEL, txn
from tests.test_reliability import make_client, post

MODEL = ROOT / "models" / "fraud_lgbm.onnx"
DSN = os.getenv("TEST_POSTGRES_DSN")
pytestmark = pytest.mark.skipif(not HAS_MODEL, reason="run training first")
ROW = np.zeros(16, dtype=np.float32)
ID = "00000000-0000-4000-8000-000000000001"


@pytest.fixture
def model(tmp_path):
    path = tmp_path / "next.onnx"
    shutil.copy(MODEL, path)
    metrics.CHALLENGER_UP.labels(path.name).set(0)
    meta = json.loads(MODEL.with_suffix(".json").read_text())
    path.with_suffix(".json").write_text(json.dumps({**meta, "version": "next-1"}))
    return path


def edit_meta(path, **kw):
    meta_path = path.with_suffix(".json")
    meta_path.write_text(json.dumps({**json.loads(meta_path.read_text()), **kw}))


def dropped(reason):
    return metrics.CHALLENGER_DROPPED.labels(reason)._value.get()


def scored():
    return metrics.CHALLENGER_SCORED._value.get()


def up(path):
    return metrics.CHALLENGER_UP.labels(path.name)._value.get()


async def until(condition, timeout=10):
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, "timed out"
        await asyncio.sleep(0.01)


def test_scores_are_compared_with_the_live_decision(redis_url, model):
    edit_meta(model, thresholds={"review": 0.0, "decline": 2.0})  # always REVIEW
    pair = metrics.CHALLENGER_COMPARISONS.labels("APPROVE", "REVIEW")
    with make_client(redis_url, challenger_model_path=model) as c:
        before, count = pair._value.get(), scored()
        assert post(c, txn("t1")).json()["decision"] == "APPROVE"
        assert post(c, txn("t2", country="KP")).json()["path"] == "hard_rule"  # no model involved, so not compared
        c.portal.call(until, lambda: scored() == count + 1)
        assert pair._value.get() == before + 1


@pytest.mark.parametrize("fault", ["missing", "no metadata", "other features", "no thresholds", "garbage"])
def test_a_bad_challenger_is_reported_and_the_gateway_works(redis_url, model, caplog, fault):
    if fault == "missing":
        model.unlink()
    elif fault == "no metadata":
        model.with_suffix(".json").unlink()
    elif fault == "other features":
        edit_meta(model, features=["amount"])
    elif fault == "no thresholds":
        edit_meta(model, thresholds={})
    else:
        model.write_bytes(b"not a model")
    with make_client(redis_url, challenger_model_path=model) as c:
        c.portal.call(until, lambda: "challenger" in caplog.text)
        assert up(model) == 0
        assert post(c, txn("t1")).json()["path"] == "model"
        assert c.app.state.pipeline.challenger._queue.qsize() == 0


def test_a_slow_challenger_drops_rows_and_never_holds_up_a_caller(redis_url, model, monkeypatch):
    monkeypatch.setattr(ch, "QUEUE", 3)

    def slow(self, X):
        time.sleep(0.5)
        return np.zeros(len(X))

    monkeypatch.setattr(ch.OnnxScorer, "score_batch", slow)
    with make_client(redis_url, challenger_model_path=model) as c:
        before = dropped("queue_full")
        for i in range(20):
            r = post(c, txn(f"t{i}", card_id=f"c{i}")).json()
            assert r["path"] == "model" and r["latency_ms"] < 200
        assert dropped("queue_full") - before >= 10
        t = time.perf_counter()
    assert time.perf_counter() - t < 2  # shutdown doesn't wait for it either


def test_errors_and_non_numbers_are_dropped_and_scoring_goes_on(model, monkeypatch):
    results = [RuntimeError("boom"), np.array([np.nan]), np.array([0.5])]

    def score(self, X):
        r = results.pop(0)
        if isinstance(r, Exception):
            raise r
        return r

    async def run():
        c = Challenger(model)
        c.start()
        await until(lambda: up(model) == 1)
        monkeypatch.setattr(ch.OnnxScorer, "score_batch", score)
        before, count = dropped("error"), scored()
        for n in (2, 1, 0):
            c.offer(ID, ROW, "APPROVE", True)
            await until(lambda n=n: len(results) == n and c._queue.empty())
        await until(lambda: scored() == count + 1)
        assert dropped("error") - before == 2
        await c.close()

    asyncio.run(run())


def test_it_rests_between_batches(model, monkeypatch):
    calls = []

    def score(self, X):
        calls.append((time.perf_counter(), len(X)))
        time.sleep(0.05)
        return np.zeros(len(X))

    async def run():
        c = Challenger(model)
        c.start()
        await until(lambda: up(model) == 1)
        monkeypatch.setattr(ch.OnnxScorer, "score_batch", score)
        for _ in range(ch.BATCH * 2):
            c.offer(ID, ROW, "APPROVE", True)
        await until(lambda: len(calls) == 2)
        await c.close()

    asyncio.run(run())
    assert [n for _, n in calls] == [ch.BATCH] * 2
    assert calls[1][0] - calls[0][0] >= 0.05 * (1 + ch.REST)


@pytest.mark.skipif(not DSN, reason="TEST_POSTGRES_DSN not set")
def test_scores_are_stored_by_decision(redis_url, model):
    async def fetch(query):
        con = await asyncpg.connect(DSN)
        try:
            return await con.fetch(query)
        finally:
            await con.close()

    asyncio.run(fetch("DROP TABLE IF EXISTS auth_ledger, challenger_scores"))
    with make_client(redis_url, challenger_model_path=model, postgres_dsn=DSN) as c:
        live = post(c, txn("t1")).json()
        stored = metrics.CHALLENGER_STORED._value.get
        c.portal.call(until, lambda: stored() >= 1)
    (row,) = asyncio.run(fetch("SELECT c.*, l.txn_id FROM challenger_scores c JOIN auth_ledger l USING (decision_id)"))
    assert (row["txn_id"], row["model_version"], row["decision"]) == ("t1", "next-1", "APPROVE")
    assert row["score"] == pytest.approx(live["score"], abs=1e-5)


def test_a_dead_database_costs_only_the_scores(model):
    async def run():
        c = Challenger(model, "postgresql://nobody@127.0.0.1:1/none")
        c.start()
        await until(lambda: up(model) == 1)
        before = dropped("not_stored")
        for n in (1, 2):
            c.offer(ID, ROW, "APPROVE", True)
            await until(lambda n=n: dropped("not_stored") == before + n)
        await c.close()

    asyncio.run(run())
