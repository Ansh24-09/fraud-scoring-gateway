"""Append-only audit ledger, written off the hot path.

Every decision (including the features the model saw and which path decided)
is queued in memory and flushed to Postgres in batches by a background task, so
an authorization never waits on a database write. Rows Postgres can't take go
to a local JSONL file: when a write fails or times out, when the queue is full,
and when shutdown runs out of time. A row is only lost, and counted as dropped,
if that file can't be written either. ``python -m gateway.reimport`` loads the
file back into Postgres; nothing runs it automatically. A row can be in both
places, which ON CONFLICT makes safe to replay.

One row is one decision, identified by a ``decision_id`` made together with the entry. A transaction
is identified by its caller and the txn_id that caller chose, and can have several decisions: the
stored answer to a retry is gone after the idempotency TTL or a Redis restart.

``decision`` is what the gateway decided, whether or not it took effect. ``mode`` says which: in
``watch`` the caller was told APPROVE. Rows from before modes existed are ``enforce``, the only
thing those versions could do. Rows from before callers were recorded have the caller ``unknown``.
"""

from __future__ import annotations

import asyncio
import fcntl
import json
import logging
import os
import struct
import uuid
from hashlib import sha256
from pathlib import Path

from . import metrics
from .schemas import Mode

log = logging.getLogger("ledger")

UNKNOWN_CALLER = "unknown"

SCHEMA = """
CREATE TABLE IF NOT EXISTS auth_ledger (
    id            BIGSERIAL PRIMARY KEY,
    decision_id   UUID        NOT NULL,
    caller        TEXT        NOT NULL,
    txn_id        TEXT        NOT NULL,
    card_id       TEXT        NOT NULL,
    merchant_id   TEXT        NOT NULL,
    amount        NUMERIC(12,2) NOT NULL,
    event_ts      DOUBLE PRECISION NOT NULL,
    mode          TEXT        NOT NULL,
    decision      TEXT        NOT NULL,
    path          TEXT        NOT NULL,
    score         DOUBLE PRECISION,
    reasons       JSONB       NOT NULL,
    features      JSONB,
    model_version TEXT,
    latency_ms    DOUBLE PRECISION NOT NULL,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);
"""

# Run after SCHEMA, on new and old tables alike. Two older tables exist: without callers, and with
# callers but without modes and decision IDs. Defaults are dropped again so that an insert that leaves
# out a caller or a mode fails instead of being stored as unknown or enforce.
#
# Changing the type of decision_id rewrites the table once, which is quicker than an UPDATE and leaves
# no dead rows. The expression must match derived_decision_id(). COALESCE keeps IDs that exist already.
#
# auth_ledger_txn used to be the unique index on (caller, txn_id), and before that on txn_id. The name now
# belongs to a constraint, to stop old gateways that restart from bringing their index back: the version with
# callers drops and recreates it, and Postgres refuses to drop a constraint's index, which rolls all of its
# upgrade back. The version before callers creates it only if the name is free.
UPGRADE = f"""
ALTER TABLE auth_ledger ADD COLUMN IF NOT EXISTS caller TEXT NOT NULL DEFAULT '{UNKNOWN_CALLER}';
ALTER TABLE auth_ledger ALTER COLUMN caller DROP DEFAULT;
ALTER TABLE auth_ledger ADD COLUMN IF NOT EXISTS mode TEXT NOT NULL DEFAULT '{Mode.enforce.value}';
ALTER TABLE auth_ledger ALTER COLUMN mode DROP DEFAULT;
ALTER TABLE auth_ledger ADD COLUMN IF NOT EXISTS decision_id UUID;
ALTER TABLE auth_ledger DROP CONSTRAINT IF EXISTS auth_ledger_txn;
DROP INDEX IF EXISTS auth_ledger_txn;
DROP INDEX IF EXISTS auth_ledger_caller_txn;
ALTER TABLE auth_ledger
    ALTER COLUMN decision_id TYPE UUID USING coalesce(decision_id, encode(substring(sha256(
        convert_to(caller || '/' || txn_id || '/' || decision || '/' || path, 'UTF8')
        || float8send(event_ts) || float8send(latency_ms)) FOR 16), 'hex')::uuid),
    ALTER COLUMN decision_id SET NOT NULL;
ALTER TABLE auth_ledger ADD CONSTRAINT auth_ledger_txn UNIQUE (decision_id);
CREATE INDEX auth_ledger_caller_txn ON auth_ledger (caller, txn_id);
"""

# Reads only the catalog, so it neither waits for a table lock nor takes one. That rules out
# pg_get_indexdef(), which locks the table.
UP_TO_DATE = """
SELECT 2 = (
    SELECT count(*) FROM pg_attribute
    WHERE attrelid = to_regclass('auth_ledger') AND attname IN ('mode', 'decision_id') AND attnotnull
) AND EXISTS (
    SELECT FROM pg_index i JOIN pg_constraint c ON c.conindid = i.indexrelid AND c.contype = 'u'
    WHERE i.indexrelid = to_regclass('auth_ledger_txn') AND i.indrelid = to_regclass('auth_ledger') AND i.indisvalid
      AND ARRAY(SELECT a.attname::text FROM pg_attribute a WHERE a.attrelid = i.indexrelid ORDER BY a.attnum)
          = ARRAY['decision_id']
) AND EXISTS (
    SELECT FROM pg_index i
    WHERE i.indexrelid = to_regclass('auth_ledger_caller_txn') AND i.indrelid = to_regclass('auth_ledger')
      AND i.indisvalid
)
"""

SCHEMA_LOCK_ID = 0x66726175  # arbitrary constant shared by every worker
SCHEMA_TIMEOUT_S = 86_400  # only there to override a shorter command_timeout on the connection
SCHEMA_WAIT_S = 10.0  # how long startup waits for the schema before serving without it
LOCK_TIMEOUT_MS = 3_000  # less than write_timeout_s, so that waiting for the lock spills no rows
LOCK_RETRY_S = 30.0

INSERT = """
INSERT INTO auth_ledger (decision_id, mode, caller, txn_id, card_id, merchant_id, amount, event_ts, decision,
                         path, score, reasons, features, model_version, latency_ms)
VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12::jsonb,$13::jsonb,$14,$15)
ON CONFLICT (decision_id) DO NOTHING
RETURNING 1
"""


def describe(e: BaseException) -> str:
    """An error without its message: Postgres and asyncpg messages can quote the row, card included."""
    detail = getattr(e, "sqlstate", None) or (os.strerror(e.errno) if isinstance(e, OSError) and e.errno else None)
    return f"{type(e).__name__} ({detail})" if detail else type(e).__name__


async def ensure_schema(con) -> None:
    """Create the table, or upgrade an older one.

    All or nothing. An upgrade locks the table until the new indexes are built, so meanwhile every
    gateway's writes time out and spill. Raises LockNotAvailableError if the table is too busy.
    """
    if await con.fetchval(UP_TO_DATE):
        return
    async with con.transaction(isolation="read_committed"):
        # A timeout set on the server or role would cut off a long index build on every attempt.
        await con.execute(
            "SELECT set_config(name, '0', true) FROM pg_settings"
            " WHERE name IN ('statement_timeout', 'transaction_timeout')"
        )
        # Several uvicorn workers start at once. Concurrent CREATE TABLE IF NOT EXISTS
        # can still collide in Postgres's catalog (duplicate key on pg_type), so
        # serialize schema changes with a transaction-scoped advisory lock.
        await con.execute("SELECT pg_advisory_xact_lock($1)", SCHEMA_LOCK_ID, timeout=SCHEMA_TIMEOUT_S)
        if await con.fetchval(UP_TO_DATE):
            return  # another worker did it while this one waited
        await con.execute(SCHEMA)
        # Inserts queue behind a waiting ALTER TABLE, so don't wait long for a slow reader.
        await con.execute(f"SET LOCAL lock_timeout = {LOCK_TIMEOUT_MS}")
        await con.execute("LOCK TABLE auth_ledger IN ACCESS EXCLUSIVE MODE")
        log.warning("creating or upgrading auth_ledger; on a big table this takes a while and writes to it wait")
        await con.execute(UPGRADE, timeout=SCHEMA_TIMEOUT_S)
    log.warning("auth_ledger is up to date")


def derived_decision_id(e: dict) -> uuid.UUID:
    """The ID of a decision from before decisions had one.

    UPGRADE computes the same for rows in the table, so a row that is there and in an old spill file is
    still one row. It covers what tells two decisions of one transaction apart, and only values that come
    back from Postgres exactly as they went in, which rules out the amount.
    """
    text = "/".join((e.get("caller", UNKNOWN_CALLER) or "", e["txn_id"], e["decision"], e["path"]))
    numbers = struct.pack(">dd", float(e["ts"]), float(e["latency_ms"]))
    return uuid.UUID(bytes=sha256(text.encode() + numbers).digest()[:16])


def insert_args(e: dict) -> tuple:
    """The parameters of INSERT for one ledger entry. Files spilled by older versions lack some fields."""
    return (
        uuid.UUID(str(e["decision_id"])) if "decision_id" in e else derived_decision_id(e),
        Mode(e.get("mode", Mode.enforce)).value,
        e.get("caller", UNKNOWN_CALLER),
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


def open_spill(path: Path) -> int:
    """Open the spill file for appending, under a shared lock that ends when it is closed.

    gateway.reimport renames the file and then takes an exclusive lock for an instant. So a
    writer either finishes before the import reads the file, or gets its lock afterwards, sees
    that the path is no longer the file it opened, and opens the new one.
    """
    for _ in range(10):  # bounded, because this can run on the event loop
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_SH)
            if os.path.samestat(os.fstat(fd), os.stat(path)):
                return fd
        except FileNotFoundError:
            pass  # renamed, and nobody has created a new one yet
        except OSError:
            return fd  # no lock support here: writing the row matters more
        os.close(fd)
    return os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)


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
            fd = open_spill(self._spill)
            try:
                while data:
                    data = data[os.write(fd, data) :]
            finally:
                os.close(fd)
        except Exception as e:
            log.error("cannot write %s: %d audit rows LOST: %s", self._spill, len(items), describe(e))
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
                    written = await self._write(self._inflight)
                metrics.LEDGER_WRITTEN.inc(written)
            except Exception as e:  # keep serving; never let the ledger take the gateway down
                if isinstance(e, TimeoutError):
                    # Postgres is hanging. Clear the backlog now, or waiting out the timeout
                    # batch by batch would fill the queue.
                    self._take_queued(self._q.maxsize)
                log.error("ledger write failed, spilling %d rows: %s", len(self._inflight), describe(e))
                await asyncio.to_thread(self._spill_rows, self._inflight)
            done, self._inflight = len(self._inflight), []
            for _ in range(done):
                self._q.task_done()

    async def _write(self, items: list[dict]) -> int:
        """Store the entries and return how many were new."""
        raise NotImplementedError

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

    async def _write(self, items: list[dict]) -> int:
        self.rows.extend(items)
        return len(items)


class PostgresLedger(Ledger):
    def __init__(self, dsn: str, **kw) -> None:
        super().__init__(**kw)
        self._dsn = dsn
        self._pool = None
        self._schema: asyncio.Task | None = None

    async def start(self) -> None:
        import asyncpg

        self._pool = await asyncpg.create_pool(self._dsn, min_size=1, max_size=4)
        # An index build can outlast any startup probe, and a gateway killed for being slow to
        # start would begin the build again. So it goes on in the background if need be.
        self._schema = asyncio.create_task(self._prepare_schema())
        await asyncio.wait({self._schema}, timeout=SCHEMA_WAIT_S)
        if not self._schema.done():
            log.warning("ledger schema is not ready yet: serving anyway, audit rows spill to %s", self._spill)
        await super().start()

    async def _prepare_schema(self) -> None:
        """Never raises. Tries again only if no work was done, so a failing index build can't loop."""
        from asyncpg import LockNotAvailableError

        while True:
            try:
                async with self._pool.acquire() as con:
                    await ensure_schema(con)
                return
            except LockNotAvailableError:
                log.warning("auth_ledger is in use, trying the upgrade again in %g s", LOCK_RETRY_S)
            except Exception as e:
                log.error(
                    "ledger schema is not ready: audit rows spill to %s until it is. Fix the cause, then"
                    " restart the gateway or run python -m gateway.reimport, which also upgrades the table: %s",
                    self._spill,
                    describe(e),
                )
                return
            await asyncio.sleep(LOCK_RETRY_S)

    async def _write(self, items: list[dict]) -> int:
        # Until the schema is ready this runs into write_timeout_s, which spills the backlog.
        await asyncio.wait({self._schema})
        async with self._pool.acquire() as con:
            # Atomic like executemany, but it also returns the rows that were new.
            return len(await con.fetchmany(INSERT, [insert_args(e) for e in items]))

    async def close(self) -> None:
        await super().close()
        if self._schema and not self._schema.done():
            # Cancelling also stops the statement in Postgres, which rolls the upgrade back.
            self._schema.cancel()
            await asyncio.wait({self._schema}, timeout=2.0)
        if self._pool:
            try:
                await asyncio.wait_for(self._pool.close(), 2.0)
            except TimeoutError:
                self._pool.terminate()
