"""One ledger row per decision, the mode column, and upgrading a table that has callers but neither of those."""

import asyncio
import json
import uuid

import asyncpg
import pytest
import redis

from gateway import ledger, metrics, reimport
from gateway.ledger import PostgresLedger, derived_decision_id, ensure_schema, insert_args
from tests.test_api import txn
from tests.test_ledger_caller import (  # noqa: F401  (spill is a fixture)
    DSN,
    OLD_INDEX,
    OLD_TABLE,
    database,
    entry,
    insert_old,
    spill,
    spilled,
    write,
)
from tests.test_reliability import make_client, post

needs_postgres = pytest.mark.skipif(not DSN, reason="TEST_POSTGRES_DSN not set")

# Copied from the version with callers but without modes and decision IDs. Don't update these: they stand
# for databases and gateway processes that already exist.
CALLER_TABLE = OLD_TABLE.replace("txn_id        TEXT", "caller TEXT NOT NULL,\n    txn_id        TEXT")
CALLER_UPGRADE = """
ALTER TABLE auth_ledger ADD COLUMN IF NOT EXISTS caller TEXT NOT NULL DEFAULT 'unknown';
ALTER TABLE auth_ledger ALTER COLUMN caller DROP DEFAULT;
DROP INDEX IF EXISTS auth_ledger_txn;
CREATE UNIQUE INDEX auth_ledger_txn ON auth_ledger (caller, txn_id);
"""
CALLER_UP_TO_DATE = """
SELECT EXISTS (
    SELECT FROM pg_index i
    WHERE i.indexrelid = to_regclass('auth_ledger_txn') AND i.indrelid = to_regclass('auth_ledger')
      AND i.indisunique AND i.indisvalid AND i.indpred IS NULL
      AND ARRAY(SELECT a.attname::text FROM pg_attribute a WHERE a.attrelid = i.indexrelid ORDER BY a.attnum)
          = ARRAY['caller', 'txn_id']
)
"""
CALLER_INSERT = """
INSERT INTO auth_ledger (caller, txn_id, card_id, merchant_id, amount, event_ts, decision, path,
                         score, reasons, features, model_version, latency_ms)
VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10::jsonb,$11::jsonb,$12,$13)
ON CONFLICT (caller, txn_id) DO NOTHING
"""
CARD = "card-secret-7"


def caller_args(e):
    fields = ("caller", "txn_id", "card_id", "merchant_id", "amount", "ts", "decision", "path", "score")
    return (*(e[f] for f in fields), json.dumps(e["reasons"]), json.dumps(e["features"]), "v1", e["latency_ms"])


def new(txn_id, **kw):
    return entry(txn_id, **{"caller": "a", "mode": "enforce", "decision_id": str(uuid.uuid4()), **kw})


async def ids(con):
    return [r["decision_id"] for r in await con.fetch("SELECT decision_id FROM auth_ledger ORDER BY id")]


async def shape(con):
    columns = await con.fetch(
        "SELECT column_name, data_type, is_nullable, column_default FROM information_schema.columns"
        " WHERE table_name = 'auth_ledger' AND column_name IN ('caller', 'mode', 'decision_id') ORDER BY 1"
    )
    indexes = await con.fetch("SELECT indexdef FROM pg_indexes WHERE tablename = 'auth_ledger' ORDER BY indexname")
    return [tuple(c) for c in columns], [i["indexdef"].replace("public.", "") for i in indexes]


CURRENT = (
    [
        ("caller", "text", "NO", None),
        ("decision_id", "uuid", "NO", None),
        ("mode", "text", "NO", None),
    ],
    [
        "CREATE INDEX auth_ledger_caller_txn ON auth_ledger USING btree (caller, txn_id)",
        "CREATE UNIQUE INDEX auth_ledger_pkey ON auth_ledger USING btree (id)",
        "CREATE UNIQUE INDEX auth_ledger_txn ON auth_ledger USING btree (decision_id)",
    ],
)
SCHEMAS = {"fresh": (), "before callers": (OLD_TABLE, OLD_INDEX), "with callers": (CALLER_TABLE, CALLER_UPGRADE)}


def test_every_decision_of_a_reused_txn_id_is_kept(spill):  # noqa: F811
    async def go():
        async with database() as con:
            before = metrics.LEDGER_WRITTEN._value.get()
            first, second = new("t1"), new("t1", decision="DECLINE", mode="watch")
            await write(spill, first, second, first)
            rows = await con.fetch("SELECT decision, mode FROM auth_ledger ORDER BY id")
            assert [tuple(r) for r in rows] == [("APPROVE", "enforce"), ("DECLINE", "watch")]
            assert metrics.LEDGER_WRITTEN._value.get() - before == 2  # rows written, not rows sent

    if not DSN:
        pytest.skip("TEST_POSTGRES_DSN not set")
    asyncio.run(go())


@needs_postgres
def test_a_txn_id_reused_after_redis_forgot_it_is_audited_twice(redis_url, spill):  # noqa: F811
    async def rows(*setup):
        async with database(*setup) as con:
            with make_client(redis_url, postgres_dsn=DSN) as c:
                assert post(c, txn("t1")).json()["decision"] == "APPROVE"
                redis.Redis.from_url(redis_url).flushdb()  # like the end of the idempotency TTL
                assert post(c, txn("t1", amount=50_000)).json()["decision"] == "DECLINE"
            return [tuple(r) for r in await con.fetch("SELECT txn_id, decision FROM auth_ledger ORDER BY id")]

    assert asyncio.run(rows()) == [("t1", "APPROVE"), ("t1", "DECLINE")]


@needs_postgres
@pytest.mark.parametrize("setup", SCHEMAS.values(), ids=SCHEMAS)
def test_every_schema_ends_up_the_same_and_is_upgraded_once(spill, setup):  # noqa: F811
    async def go():
        async with database(*setup) as con:
            await ensure_schema(con)
            assert await shape(con) == CURRENT
            files = "SELECT array_agg(relfilenode ORDER BY relname) FROM pg_class WHERE relname LIKE 'auth_ledger%'"
            before = await con.fetchval(files)
            await ensure_schema(con)
            assert await con.fetchval(files) == before  # neither the table nor an index was rebuilt

    asyncio.run(go())


@needs_postgres
def test_running_the_upgrade_again_keeps_the_ids(spill):  # noqa: F811
    async def go():
        async with database() as con:
            await write(spill, new("t1"))
            before = await ids(con)
            await con.execute(ledger.UPGRADE)
            assert await ids(con) == before and await shape(con) == CURRENT

    asyncio.run(go())


@needs_postgres
@pytest.mark.parametrize("version", ["before callers", "with callers"])
def test_rows_in_both_an_old_table_and_an_old_spill_file(spill, version, capsys):  # noqa: F811
    """A write can time out after Postgres committed it, so the row was spilled too."""
    names = {"before callers": {}, "with callers": {"caller": "shop"}}[version]
    awkward = dict(amount=0.005, latency_ms=0.1 + 0.2, score=None, ts=1_767_300_000.123457)
    old = [entry("t1", **names), entry("t2", **names, **awkward), entry("t3", **names, ts=1_767_300_000)]

    async def go():
        async with database(*SCHEMAS[version]) as con:
            for e in old:
                if names:
                    await con.execute(CALLER_INSERT, *caller_args(e))
                else:
                    await insert_old(con, e["txn_id"]) if e["txn_id"] == "t1" else None
            in_table = await con.fetchval("SELECT count(*) FROM auth_ledger")
            for _ in range(2):  # the same file twice
                spill.write_text("".join(json.dumps(e) + "\n" for e in old))
                assert await asyncio.to_thread(reimport.main) == 0
            rows = await con.fetch("SELECT decision_id, mode FROM auth_ledger")
            assert {r["decision_id"] for r in rows} == {derived_decision_id(e) for e in old}
            assert len(rows) == 3 and {r["mode"] for r in rows} == {"enforce"}
            assert f"{3 - in_table} inserted, {in_table} already existed" in capsys.readouterr().out

    asyncio.run(go())


@needs_postgres
def test_a_second_decision_in_an_old_spill_file_is_kept(spill):  # noqa: F811
    async def go():
        async with database(*SCHEMAS["with callers"]) as con:
            await con.execute(CALLER_INSERT, *caller_args(entry("t1", caller="a")))
            spill.write_text(json.dumps(entry("t1", caller="a", decision="DECLINE", latency_ms=2.5)) + "\n")
            assert await asyncio.to_thread(reimport.main) == 0
            assert await con.fetchval("SELECT count(*) FROM auth_ledger") == 2

    asyncio.run(go())


@needs_postgres
def test_a_spilled_row_without_a_mode_is_enforce_and_a_wrong_one_is_rejected(spill, capsys):  # noqa: F811
    async def go():
        async with database() as con:
            lines = [entry("t1", caller="a"), new("t2", mode="watch")]
            lines += [new("t3", mode=m) for m in (None, "", "Watch", 1)] + [new("t4", decision_id=i) for i in ("x", 7)]
            spill.write_text("".join(json.dumps(e) + "\n" for e in lines))
            assert await asyncio.to_thread(reimport.main) == 2
            rows = await con.fetch("SELECT txn_id, mode FROM auth_ledger ORDER BY txn_id")
            assert [tuple(r) for r in rows] == [("t1", "enforce"), ("t2", "watch")]

    asyncio.run(go())
    assert "2 inserted, 0 already existed, 6 rejected" in capsys.readouterr().out


@needs_postgres
def test_gateway_with_callers_during_a_rolling_deploy(spill, monkeypatch):  # noqa: F811
    """Still running: its rows spill. Restarted: it can't bring its unique index back, and its rows spill too."""

    async def go():
        async with database(*SCHEMAS["with callers"]) as con:
            await con.execute(CALLER_INSERT, *caller_args(entry("t0", caller="a")))
            old = PostgresLedger(DSN, spill=spill)
            await old.start()  # the upgrade; from here on it behaves like the version with callers
            with monkeypatch.context() as m:
                m.setattr(ledger, "INSERT", CALLER_INSERT)
                m.setattr(ledger, "insert_args", caller_args)
                old.record(entry("t1", caller="a"))
                await old.close()
                assert spilled(spill) == ["t1"]

                m.setattr(ledger, "SCHEMA", CALLER_TABLE)
                m.setattr(ledger, "UPGRADE", CALLER_UPGRADE)
                m.setattr(ledger, "UP_TO_DATE", CALLER_UP_TO_DATE)
                restarted = PostgresLedger(DSN, spill=spill)
                await restarted.start()
                restarted.record(entry("t2", caller="a"))
                await restarted.close()
            assert spilled(spill) == ["t1", "t2"]
            assert await shape(con) == CURRENT
            with pytest.raises(asyncpg.DependentObjectsStillExistError):
                await con.execute(CALLER_UPGRADE)

            assert await asyncio.to_thread(reimport.main) == 0
            await write(spill, new("t0"))  # a new decision for an old transaction
            rows = await con.fetch("SELECT txn_id FROM auth_ledger ORDER BY txn_id")
            assert [r["txn_id"] for r in rows] == ["t0", "t0", "t1", "t2"]

    asyncio.run(go())


def test_an_entry_keeps_its_id_and_an_old_one_gets_the_same_every_time():
    e = new("t1")
    assert insert_args(e)[0] == uuid.UUID(e["decision_id"])
    old = entry("t1")
    assert insert_args(old)[0] == insert_args(json.loads(json.dumps(old)))[0] == derived_decision_id(old)
    others = [entry("t2"), entry("t1", caller="b"), entry("t1", ts=1.0), entry("t1", latency_ms=9.0)]
    assert len({derived_decision_id(e) for e in [old, *others]}) == 5


@needs_postgres
def test_database_errors_are_logged_without_row_data(spill, caplog):  # noqa: F811
    async def go():
        async with database() as con:
            await write(spill, new("t1", card_id=CARD, amount=1e12), new("t1", card_id=CARD, amount=CARD))
            await con.execute("ALTER TABLE auth_ledger ADD CHECK (card_id <> 'card-secret-7')")
            await write(spill, new("t2", card_id=CARD))
        async with database(OLD_TABLE) as con:  # duplicates, so the upgrade fails and names a key
            for _ in range(2):
                await con.execute(
                    "INSERT INTO auth_ledger (txn_id, card_id, merchant_id, amount, event_ts, decision, path, reasons,"
                    " latency_ms) VALUES ('t', $1, 'm', 1, 1, 'APPROVE', 'model', '[]', 1)",
                    CARD,
                )
            await write(spill, new("t3"))

    asyncio.run(go())
    assert "ledger write failed" in caplog.text and "ledger schema is not ready" in caplog.text
    assert "CheckViolationError" in caplog.text and "23514" in caplog.text
    assert CARD not in caplog.text and "Traceback" not in caplog.text and "Failing row" not in caplog.text
