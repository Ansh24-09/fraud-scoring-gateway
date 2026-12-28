"""Append-only audit ledger, written off the hot path.

Every decision (including the features the model saw and which path decided)
is queued in memory and flushed to Postgres in batches by a background task, so
an authorization never waits on a database write. Rows Postgres can't take go
to a local JSONL file: when a write fails or times out, when the queue is full,
and when shutdown runs out of time. A row is only lost, and counted as dropped,
if that file can't be written either. Nothing re-imports the file automatically;
a row can be in both places, which ON CONFLICT makes safe to replay.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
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
    def __init__(
        self,
        maxsize: int = 50_000,
        batch: int = 500,
        spill: Path = Path("ledger_spill.jsonl"),
        write_timeout_s: float = 5.0,
    ):
        self._q: asyncio.Queue[dict] = asyncio.Queue(maxsize=maxsize)
        self._batch = batch
        self._spill = spill
        self._write_timeout = write_timeout_s
        self._inflight: list[dict] = []  # taken off the queue, not yet written or spilled
        self._task: asyncio.Task | None = None

    def record(self, entry: dict) -> None:
        try:
            self._q.put_nowait(entry)
        except asyncio.QueueFull:
            # Last resort: this blocks the event loop briefly, but an audit row outranks latency.
            self._spill_rows([entry])

    def _spill_rows(self, items: list[dict]) -> None:
        """Append rows to the spill file. Never raises: neither a request nor the writer may die here."""
        try:
            data = "".join(json.dumps(e) + "\n" for e in items).encode()
            # One append per call, so rows from several workers don't interleave.
            fd = os.open(self._spill, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            try:
                while data:
                    data = data[os.write(fd, data) :]
            finally:
                os.close(fd)
        except Exception:
            log.exception("cannot write %s: %d audit rows LOST", self._spill, len(items))
            metrics.LEDGER_DROPPED.inc(len(items))
        else:
            metrics.LEDGER_SPILLED.inc(len(items))

    async def start(self) -> None:
        self._task = asyncio.create_task(self._run())

    def _take_queued(self, limit: int) -> None:
        while len(self._inflight) < limit and not self._q.empty():
            self._inflight.append(self._q.get_nowait())

    async def _run(self) -> None:
        while True:
            self._inflight = [await self._q.get()]
            self._take_queued(self._batch)
            try:
                async with asyncio.timeout(self._write_timeout):
                    await self._write(self._inflight)
                metrics.LEDGER_WRITTEN.inc(len(self._inflight))
            except Exception as e:  # keep serving; never let the ledger take the gateway down
                if isinstance(e, TimeoutError):
                    # Postgres is hanging. Clear the backlog now, or waiting out the timeout
                    # batch by batch would fill the queue.
                    self._take_queued(self._q.maxsize)
                log.exception("ledger write failed, spilling %d rows", len(self._inflight))
                await asyncio.to_thread(self._spill_rows, self._inflight)
            done, self._inflight = len(self._inflight), []
            for _ in range(done):
                self._q.task_done()

    async def close(self, timeout: float = 5.0) -> None:
        """Write what is queued, for at most ``timeout`` seconds, then spill the rest."""
        if self._task is None:
            return
        try:
            await asyncio.wait_for(self._q.join(), timeout)
        except TimeoutError:
            log.warning("ledger still busy at shutdown, spilling the remaining rows")
        self._task.cancel()
        await asyncio.gather(self._task, return_exceptions=True)
        self._task = None
        left = self._inflight + [self._q.get_nowait() for _ in range(self._q.qsize())]
        self._inflight = []
        if left:
            self._spill_rows(left)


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
            try:
                await asyncio.wait_for(self._pool.close(), 2.0)
            except TimeoutError:
                self._pool.terminate()
