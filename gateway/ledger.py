"""Append-only audit ledger, written off the hot path.

Every decision (including the features the model saw and which path decided)
is queued in memory and flushed to Postgres in batches by a background task, so
an authorization never waits on a database write. If the queue is full, entries
spill to a local JSONL file instead of being dropped.
"""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path

from . import metrics

log = logging.getLogger("ledger")

SCHEMA = """
CREATE TABLE IF NOT EXISTS auth_ledger (
    id            BIGSERIAL PRIMARY KEY,
    txn_id        TEXT        NOT NULL,
    card_id       TEXT        NOT NULL,
    merchant_id   TEXT        NOT NULL,
    amount        NUMERIC(12,2) NOT NULL,
    event_ts      DOUBLE PRECISION NOT NULL,
    decision      TEXT        NOT NULL,
    path          TEXT        NOT NULL,
    score         DOUBLE PRECISION,
    reasons       JSONB       NOT NULL,
    features      JSONB,
    model_version TEXT,
    latency_ms    DOUBLE PRECISION NOT NULL,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX IF NOT EXISTS auth_ledger_txn ON auth_ledger (txn_id);
"""

SCHEMA_LOCK_ID = 0x66726175  # arbitrary constant shared by every worker

INSERT = """
INSERT INTO auth_ledger (txn_id, card_id, merchant_id, amount, event_ts, decision, path,
                         score, reasons, features, model_version, latency_ms)
VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9::jsonb,$10::jsonb,$11,$12)
ON CONFLICT (txn_id) DO NOTHING
"""


class Ledger:
    def __init__(self, maxsize: int = 50_000, batch: int = 500, spill: Path = Path("ledger_spill.jsonl")):
        self._q: asyncio.Queue[dict] = asyncio.Queue(maxsize=maxsize)
        self._batch = batch
        self._spill = spill
        self._task: asyncio.Task | None = None

    def record(self, entry: dict) -> None:
        try:
            self._q.put_nowait(entry)
        except asyncio.QueueFull:
            metrics.LEDGER_SPILLED.inc()
            with self._spill.open("a") as f:
                f.write(json.dumps(entry) + "\n")

    async def start(self) -> None:
        self._task = asyncio.create_task(self._run())

    async def _run(self) -> None:
        while True:
            first = await self._q.get()
            items = [first]
            while len(items) < self._batch and not self._q.empty():
                items.append(self._q.get_nowait())
            try:
                await self._write(items)
                metrics.LEDGER_WRITTEN.inc(len(items))
            except Exception:  # keep serving; never let the ledger take the gateway down
                log.exception("ledger write failed, spilling %d rows", len(items))
                metrics.LEDGER_SPILLED.inc(len(items))
                with self._spill.open("a") as f:
                    for e in items:
                        f.write(json.dumps(e) + "\n")

    async def _write(self, items: list[dict]) -> None:
        raise NotImplementedError

    async def drain(self, timeout: float = 5.0) -> None:
        deadline = asyncio.get_running_loop().time() + timeout
        while not self._q.empty() and asyncio.get_running_loop().time() < deadline:
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.05)

    async def close(self) -> None:
        await self.drain()
        if self._task:
            self._task.cancel()


class MemoryLedger(Ledger):
    """Used in tests and when no Postgres DSN is configured."""

    def __init__(self, **kw) -> None:
        super().__init__(**kw)
        self.rows: list[dict] = []

    async def _write(self, items: list[dict]) -> None:
        self.rows.extend(items)


class PostgresLedger(Ledger):
    def __init__(self, dsn: str, **kw) -> None:
        super().__init__(**kw)
        self._dsn = dsn
        self._pool = None

    async def start(self) -> None:
        import asyncpg

        self._pool = await asyncpg.create_pool(self._dsn, min_size=1, max_size=4)
        async with self._pool.acquire() as con, con.transaction():
            # Several uvicorn workers start at once. Concurrent CREATE TABLE IF NOT EXISTS
            # can still collide in Postgres's catalog (duplicate key on pg_type), so
            # serialize schema creation with a transaction-scoped advisory lock.
            await con.execute("SELECT pg_advisory_xact_lock($1)", SCHEMA_LOCK_ID)
            await con.execute(SCHEMA)
        await super().start()

    async def _write(self, items: list[dict]) -> None:
        rows = [
            (
                e["txn_id"],
                e["card_id"],
                e["merchant_id"],
                e["amount"],
                e["ts"],
                e["decision"],
                e["path"],
                e["score"],
                json.dumps(e["reasons"]),
                json.dumps(e.get("features")),
                e.get("model_version"),
                e["latency_ms"],
            )
            for e in items
        ]
        async with self._pool.acquire() as con:
            await con.executemany(INSERT, rows)

    async def close(self) -> None:
        await super().close()
        if self._pool:
            await self._pool.close()
