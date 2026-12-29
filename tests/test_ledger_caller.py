"""The caller column of the audit ledger, and upgrading a database made before it existed.

tests/test_ledger_decisions.py covers the later schema with callers, and what the current one adds.
"""

import asyncio
import json
import os
import time
from contextlib import asynccontextmanager

import asyncpg
import pytest

from gateway import ledger, reimport
from gateway.ledger import PostgresLedger, ensure_schema

DSN = os.getenv("TEST_POSTGRES_DSN")
pytestmark = pytest.mark.skipif(not DSN, reason="TEST_POSTGRES_DSN not set")

# Copied from the last version without callers. Don't update these: they stand for databases
# and gateway processes that already exist.
OLD_TABLE = """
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
"""
OLD_INDEX = "CREATE UNIQUE INDEX IF NOT EXISTS auth_ledger_txn ON auth_ledger (txn_id);"
OLD_INSERT = """
INSERT INTO auth_ledger (txn_id, card_id, merchant_id, amount, event_ts, decision, path,
                         score, reasons, features, model_version, latency_ms)
VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9::jsonb,$10::jsonb,$11,$12)
ON CONFLICT (txn_id) DO NOTHING
"""


def entry(txn_id, **kw):
    e = dict(txn_id=txn_id, card_id="c1", merchant_id="m1", amount=12.34, ts=1_767_300_000.0, decision="APPROVE")
    e |= dict(path="model", score=0.1, reasons=["r"], features={"amount": 12.34}, model_version="v1", latency_ms=1.5)
    return e | kw


def old_args(e):
    fields = ("txn_id", "card_id", "merchant_id", "amount", "ts", "decision", "path", "score")
    return (*(e[f] for f in fields), json.dumps(e["reasons"]), json.dumps(e["features"]), "v1", e["latency_ms"])


@pytest.fixture
def spill(tmp_path, monkeypatch):
    path = tmp_path / "spill.jsonl"
    monkeypatch.setenv("LEDGER_SPILL_PATH", str(path))
    monkeypatch.setenv("POSTGRES_DSN", DSN)
    return path


@asynccontextmanager
async def database(*setup):
    """A connection to a database without auth_ledger, after running ``setup``."""
    con = await asyncpg.connect(DSN)
    try:
        await con.execute("DROP TABLE IF EXISTS auth_ledger")
        for statement in setup:
            await con.execute(statement)
        yield con
    finally:
        con.terminate()


async def insert_old(con, *txn_ids):
    await con.executemany(OLD_INSERT, [old_args(entry(t)) for t in txn_ids])


async def rows(con):
    return [tuple(r) for r in await con.fetch("SELECT caller, txn_id FROM auth_ledger ORDER BY caller, txn_id")]


async def unique_indexes(con):
    found = await con.fetch("SELECT indexdef FROM pg_indexes WHERE tablename = 'auth_ledger'")
    return sorted(d[d.rindex("(") :] for d in (r["indexdef"] for r in found) if "UNIQUE" in d and "(id)" not in d)


async def caller_column(con):
    r = await con.fetchrow(
        "SELECT data_type, is_nullable, column_default FROM information_schema.columns"
        " WHERE table_name = 'auth_ledger' AND column_name = 'caller'"
    )
    return r and tuple(r)


async def write(spill, *entries, **kw):
    lg = PostgresLedger(DSN, spill=spill, **kw)
    await lg.start()
    for e in entries:
        lg.record(e)
    await lg.close()


async def until(condition, timeout=10):
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, "timed out"
        await asyncio.sleep(0.02)


def spilled(spill):
    return [json.loads(line)["txn_id"] for line in spill.read_text().splitlines()] if spill.exists() else []


UPGRADED = (("text", "NO", None), ["(decision_id)"])


async def shape(con):
    return await caller_column(con), await unique_indexes(con)


def test_fresh_database(spill):
    async def go():
        async with database() as con:
            await write(spill, entry("t1", caller="shop"), entry("t1", caller="shop"))
            assert await shape(con) == UPGRADED
            assert await rows(con) == [("shop", "t1")]

    asyncio.run(go())
    assert spilled(spill) == []


def test_same_txn_id_from_two_callers_is_two_rows(spill):
    async def go():
        async with database(OLD_TABLE, OLD_INDEX) as con:
            await insert_old(con, "t1")
            await write(spill, entry("t1", caller="a"), entry("t1", caller="b"), entry("t1", caller="a"))
            assert await rows(con) == [("a", "t1"), ("b", "t1"), ("unknown", "t1")]

    asyncio.run(go())
    assert spilled(spill) == []


def test_upgrade_of_a_populated_table_and_again(spill):
    async def go():
        async with database(OLD_TABLE, OLD_INDEX) as con:
            await insert_old(con, "t1", "t2")
            before = [tuple(r) for r in await con.fetch("SELECT * FROM auth_ledger ORDER BY id")]
            await ensure_schema(con)
            assert await shape(con) == UPGRADED
            assert await rows(con) == [("unknown", "t1"), ("unknown", "t2")]
            after = await con.fetch("SELECT * FROM auth_ledger ORDER BY id")
            assert [
                tuple(v for k, v in r.items() if k not in ("caller", "mode", "decision_id")) for r in after
            ] == before
            index = await con.fetchval("SELECT 'auth_ledger_txn'::regclass::oid")
            await ensure_schema(con)
            assert await con.fetchval("SELECT 'auth_ledger_txn'::regclass::oid") == index  # not rebuilt
            assert await shape(con) == UPGRADED

    asyncio.run(go())


@pytest.mark.parametrize("setup", [(), (OLD_TABLE, OLD_INDEX)], ids=["fresh", "old"])
def test_concurrent_startups(spill, setup):
    async def go():
        async with database(*setup) as con:
            if setup:
                await insert_old(con, "t0")
            await asyncio.gather(*(write(spill, entry("t1", caller=f"w{i}")) for i in range(6)))
            assert await shape(con) == UPGRADED
            assert await rows(con) == sorted(
                [(f"w{i}", "t1") for i in range(6)] + ([("unknown", "t0")] if setup else [])
            )

    asyncio.run(go())
    assert spilled(spill) == []


def test_an_upgraded_table_is_not_locked_at_startup(spill):
    async def go():
        async with database() as con:
            await ensure_schema(con)
            async with con.transaction():
                await con.execute("LOCK TABLE auth_ledger IN ACCESS EXCLUSIVE MODE")
                other = await asyncpg.connect(DSN)
                try:
                    await asyncio.wait_for(ensure_schema(other), 5)
                finally:
                    other.terminate()

    asyncio.run(go())


def test_failed_upgrade_spills_and_leaves_the_table_alone(spill, caplog):
    async def go():
        # Without the old index the table can hold duplicates, which the new index refuses.
        async with database(OLD_TABLE) as con:
            for _ in range(2):
                await con.execute(OLD_INSERT.replace("ON CONFLICT (txn_id) DO NOTHING", ""), *old_args(entry("t0")))
            await write(spill, entry("t1", caller="a"))
            assert await caller_column(con) is None
            assert await con.fetchval("SELECT count(*) FROM auth_ledger") == 2

            await con.execute("DELETE FROM auth_ledger WHERE id = (SELECT max(id) FROM auth_ledger)")
            assert await asyncio.to_thread(reimport.main) == 0
            assert await rows(con) == [("a", "t1"), ("unknown", "t0")]

    asyncio.run(go())
    assert "ledger schema is not ready" in caplog.text


def test_slow_upgrade_does_not_hold_up_startup_or_lose_rows(spill, monkeypatch):
    monkeypatch.setattr(ledger, "SCHEMA_WAIT_S", 0.2)

    async def go():
        async with database(OLD_TABLE, OLD_INDEX) as con:
            await insert_old(con, "t0")
            lg = PostgresLedger(DSN, spill=spill, write_timeout_s=0.3)
            async with con.transaction():  # stands for another worker building the index
                await con.execute("SELECT pg_advisory_xact_lock($1)", ledger.SCHEMA_LOCK_ID)
                await asyncio.wait_for(lg.start(), 3)
                lg.record(entry("t1", caller="a"))
                await until(lambda: spilled(spill) == ["t1"])
            lg.record(entry("t2", caller="a"))
            await lg.close()
            assert await rows(con) == [("a", "t2"), ("unknown", "t0")]

    asyncio.run(go())
    assert spilled(spill) == ["t1"]


def test_upgrade_gives_way_to_a_long_reader_and_tries_again(spill, monkeypatch):
    monkeypatch.setattr(ledger, "SCHEMA_WAIT_S", 0.1)
    monkeypatch.setattr(ledger, "LOCK_TIMEOUT_MS", 200)
    monkeypatch.setattr(ledger, "LOCK_RETRY_S", 0.2)

    async def go():
        async with database(OLD_TABLE, OLD_INDEX) as con, asyncpg.create_pool(DSN, min_size=1) as pool:
            lg = PostgresLedger(DSN, spill=spill)
            async with con.transaction():
                await con.execute("LOCK TABLE auth_ledger IN ACCESS SHARE MODE")  # a report or pg_dump
                await lg.start()
                # An old process can still write in between, instead of queueing behind the upgrade.
                await asyncio.wait_for(insert_old(pool, "t0"), 5)
                await asyncio.sleep(0.5)
            lg.record(entry("t1", caller="a"))
            await lg.close()
            assert await rows(con) == [("a", "t1"), ("unknown", "t0")]

    asyncio.run(go())
    assert spilled(spill) == []


def test_shutdown_during_the_upgrade(spill, monkeypatch):
    monkeypatch.setattr(ledger, "SCHEMA_WAIT_S", 0.1)

    async def go():
        async with database(OLD_TABLE, OLD_INDEX) as con:
            async with con.transaction():
                await con.execute("SELECT pg_advisory_xact_lock($1)", ledger.SCHEMA_LOCK_ID)
                await write(spill, entry("t1", caller="a"), write_timeout_s=0.2)
            assert await caller_column(con) is None
            await write(spill, entry("t2", caller="a"))
            assert await rows(con) == [("a", "t2")]

    asyncio.run(go())
    assert spilled(spill) == ["t1"]


def test_upgrade_outlasts_client_and_server_statement_timeouts():
    """Otherwise a big table's index build would be cut off and started over, every time."""

    async def go():
        async with database(OLD_TABLE, OLD_INDEX) as con:
            other = await asyncpg.connect(DSN, command_timeout=0.3, server_settings={"statement_timeout": "300"})
            try:
                async with con.transaction():
                    await con.execute("SELECT pg_advisory_xact_lock($1)", ledger.SCHEMA_LOCK_ID)
                    upgrade = asyncio.create_task(ensure_schema(other))
                    await asyncio.sleep(1)
                await upgrade
            finally:
                other.terminate()
            assert await shape(con) == UPGRADED

    asyncio.run(go())


def test_old_gateway_during_a_rolling_deploy_spills_and_is_reimported(spill, monkeypatch):
    async def go():
        async with database(OLD_TABLE, OLD_INDEX) as con:
            await insert_old(con, "t0")
            old = PostgresLedger(DSN, spill=spill)
            await old.start()  # the upgrade; from here on it behaves like the old version
            with monkeypatch.context() as m:
                m.setattr(ledger, "INSERT", OLD_INSERT)
                m.setattr(ledger, "insert_args", old_args)
                old.record(entry("t1"))
                await old.close()
            assert spilled(spill) == ["t1"]

            # An old process that restarts now must not bring its unique index back.
            await con.execute(OLD_TABLE + OLD_INDEX)
            assert await shape(con) == UPGRADED

            assert await asyncio.to_thread(reimport.main) == 0
            assert await rows(con) == [("unknown", "t0"), ("unknown", "t1")]

    asyncio.run(go())
