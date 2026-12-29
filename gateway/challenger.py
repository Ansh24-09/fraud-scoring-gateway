"""Scores a second model next to the live one, to compare them on real traffic before a switch.

A challenger can't change an answer. The pipeline hands over a decision that is already made, which
costs one append to a bounded queue. Everything else happens here:

* Loading and inference run on one thread of their own, and ONNX Runtime releases the GIL.
* After each batch the thread rests for ``REST`` times as long as the batch took, so even a very slow
  model uses at most 1 / (1 + REST) of a core per worker.
* What doesn't fit in the queue is dropped and counted. So is everything that fails.
* A model that can't be loaded is logged and shown as fraud_challenger_up 0. The gateway runs without it.

It does share the process: a model that needs too much memory, or crashes ONNX Runtime, takes the worker
with it. Try a new model with ``python -m gateway.challenger MODEL.onnx`` first.

Scores go to the table ``challenger_scores``, by decision ID, when Postgres is configured. They are not
audit data, so they don't spill to disk.
"""

from __future__ import annotations

import asyncio
import logging
import math
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np

from . import metrics
from .features import N_FEATURES
from .ledger import describe
from .scorer import OnnxScorer, decide

log = logging.getLogger("challenger")

QUEUE = 2_000  # rows waiting, about 1 MB
BATCH = 128
PAUSE_S = 0.05  # at least this long between batches, so that rows gather
REST = 4
DB_TIMEOUT_S = 5.0
DB_RETRY_S = 30.0
SCHEMA_LOCK_ID = 0x66726176  # not the ledger's, whose upgrade can take long

SCHEMA = """
CREATE TABLE IF NOT EXISTS challenger_scores (
    decision_id   UUID        NOT NULL,
    model_version TEXT        NOT NULL,
    score         DOUBLE PRECISION NOT NULL,
    decision      TEXT        NOT NULL,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (decision_id, model_version)
);
"""
INSERT = """
INSERT INTO challenger_scores (decision_id, model_version, score, decision)
SELECT d, $2, s, a FROM unnest($1::uuid[], $3::float8[], $4::text[]) t(d, s, a)
ON CONFLICT DO NOTHING
"""


def load(path: Path) -> OnnxScorer:
    """Load a challenger. Stricter than for the live model, because its metadata must be there."""
    if not path.exists():
        raise ValueError(f"{path} does not exist")
    model = OnnxScorer(path)  # checks the feature list
    if not model.meta.get("features") or not {"review", "decline"} <= set(model.meta.get("thresholds") or {}):
        raise ValueError(f"{path.with_suffix('.json')} must have the features and thresholds of the model")
    if model.score_batch(np.zeros((2, N_FEATURES), dtype=np.float32)).shape != (2,):
        raise ValueError("the model does not return one score per row")
    return model


class Challenger:
    def __init__(self, path: Path, dsn: str | None = None) -> None:
        self._path = path
        self._dsn = dsn
        self._queue: asyncio.Queue[tuple[str, np.ndarray, str, bool]] = asyncio.Queue(maxsize=QUEUE)
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="challenger")
        self._task: asyncio.Task | None = None
        self._accepting = True
        self._db = None
        self._db_retry_at = 0.0

    def start(self) -> None:
        self._task = asyncio.create_task(self._run())

    def offer(self, decision_id: str, row: np.ndarray, live: str, compare: bool) -> None:
        """Queue a decided transaction. ``compare`` says whether the live model made the decision."""
        if not self._accepting:
            return
        try:
            self._queue.put_nowait((decision_id, row, live, compare))
        except asyncio.QueueFull:
            metrics.CHALLENGER_DROPPED.labels("queue_full").inc()

    async def _run(self) -> None:
        loop = asyncio.get_running_loop()
        up = metrics.CHALLENGER_UP.labels(self._path.name)
        up.set(0)
        try:
            model = await loop.run_in_executor(self._pool, load, self._path)
        except Exception as e:
            self._accepting = False
            while not self._queue.empty():
                self._queue.get_nowait()
            log.error("running without the challenger model: %s: %s", type(e).__name__, e)
            return
        up.set(1)
        log.info("loaded challenger model %s", model.version)
        while True:
            batch = [await self._queue.get()]
            while len(batch) < BATCH and not self._queue.empty():
                batch.append(self._queue.get_nowait())
            started = time.perf_counter()
            try:
                rows = np.stack([row for _, row, _, _ in batch])
                scores = await loop.run_in_executor(self._pool, model.score_batch, rows)
                took = time.perf_counter() - started
                await self._record(model, batch, scores)
            except Exception as e:
                took = 0.25  # so that a model that always fails is tried about once a second
                metrics.CHALLENGER_DROPPED.labels("error").inc(len(batch))
                log.error("challenger model failed on %d rows: %s", len(batch), type(e).__name__)
            await asyncio.sleep(max(PAUSE_S, REST * took))

    async def _record(self, model: OnnxScorer, batch: list, scores: np.ndarray) -> None:
        t = model.meta["thresholds"]
        ids, kept, decisions = [], [], []
        for (decision_id, _, live, compare), score in zip(batch, scores.tolist(), strict=True):
            if not math.isfinite(score):
                metrics.CHALLENGER_DROPPED.labels("error").inc()
                continue
            decision = decide(score, t["review"], t["decline"]).value
            if compare:
                metrics.CHALLENGER_COMPARISONS.labels(live, decision).inc()
            ids.append(decision_id)
            kept.append(score)
            decisions.append(decision)
        metrics.CHALLENGER_SCORED.inc(len(ids))
        if self._dsn and ids:
            await self._store(ids, model.version, kept, decisions)

    async def _store(self, ids: list[str], version: str, scores: list[float], decisions: list[str]) -> None:
        if time.monotonic() >= self._db_retry_at:
            try:
                async with asyncio.timeout(DB_TIMEOUT_S):
                    if self._db is None:
                        self._db = await self._connect()
                    await self._db.execute(INSERT, ids, version, scores, decisions)
                metrics.CHALLENGER_STORED.inc(len(ids))
                return
            except Exception as e:
                log.error("cannot store challenger scores, trying again in %g s: %s", DB_RETRY_S, describe(e))
                self._db_retry_at = time.monotonic() + DB_RETRY_S
                self._disconnect()
        metrics.CHALLENGER_DROPPED.labels("not_stored").inc(len(ids))

    async def _connect(self):
        import asyncpg

        con = await asyncpg.connect(self._dsn)
        try:
            if not await con.fetchval("SELECT to_regclass('challenger_scores') IS NOT NULL"):
                async with con.transaction():  # several workers start at once, see ledger.ensure_schema
                    await con.execute("SELECT pg_advisory_xact_lock($1)", SCHEMA_LOCK_ID)
                    await con.execute(SCHEMA)
        except BaseException:
            con.terminate()
            raise
        return con

    def _disconnect(self) -> None:
        if self._db is not None:
            self._db.terminate()
            self._db = None

    async def close(self) -> None:
        """Stop at once. What is still queued is dropped."""
        self._accepting = False
        if self._task:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
        if left := self._queue.qsize():
            metrics.CHALLENGER_DROPPED.labels("shutdown").inc(left)
        self._pool.shutdown(wait=False, cancel_futures=True)
        self._disconnect()


def main() -> None:
    """``python -m gateway.challenger MODEL.onnx`` checks a model before it is configured."""
    if len(sys.argv) != 2:
        sys.exit("usage: python -m gateway.challenger MODEL.onnx")
    try:
        model = load(Path(sys.argv[1]))
    except Exception as e:
        sys.exit(f"not usable as a challenger: {type(e).__name__}: {e}")
    print(f"ok: {model.version}, thresholds {model.meta['thresholds']}")


if __name__ == "__main__":
    main()
