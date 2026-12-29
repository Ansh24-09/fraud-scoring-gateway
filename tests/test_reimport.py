"""gateway.reimport: loading spilled audit rows back into Postgres."""

import asyncio
import fcntl
import json
import multiprocessing
import os
import threading
import time
from pathlib import Path

import asyncpg
import pytest

from gateway import ledger, reimport
from gateway.ledger import Ledger

DSN = os.getenv("TEST_POSTGRES_DSN")
needs_postgres = pytest.mark.skipif(not DSN, reason="TEST_POSTGRES_DSN not set")
CARD = "card-secret-1"


def entry(txn_id, **kw):
    e = dict(txn_id=txn_id, card_id=CARD, merchant_id="m1", amount=12.34, ts=1_767_300_000.0, decision="APPROVE")
    e |= dict(path="model", score=0.1, reasons=["r"], features={"amount": 12.34}, model_version="v1", latency_ms=1.5)
    return e | kw


def sql(query):
    async def go():
        con = await asyncpg.connect(DSN)
        try:
            return await con.fetch(query)
        finally:
            await con.close()

    return asyncio.run(go())


def callers():
    return [tuple(r) for r in sql("SELECT caller, txn_id FROM auth_ledger ORDER BY caller, txn_id")]


def txn_ids():
    return sorted(r["txn_id"] for r in sql("SELECT txn_id FROM auth_ledger"))


@pytest.fixture
def spill(tmp_path, monkeypatch):
    path = tmp_path / "spill.jsonl"
    monkeypatch.setenv("LEDGER_SPILL_PATH", str(path))
    monkeypatch.setenv("POSTGRES_DSN", DSN or "postgresql://nobody@127.0.0.1:1/none")
    if DSN:
        sql("DROP TABLE IF EXISTS auth_ledger")
    return path


def write(path, *entries):
    Ledger(spill=path)._spill_rows(list(entries))


def others(spill):
    """Files left next to the spill file, apart from the import's lock."""
    return sorted(p.name.split("-")[0] for p in spill.parent.iterdir() if p.suffix != ".lock")


# --- Without Postgres --------------------------------------------------------


def test_nothing_to_import(spill, capsys):
    assert reimport.main() == 0
    assert "nothing to import" in capsys.readouterr().out


def test_missing_dsn(spill, monkeypatch, capsys):
    monkeypatch.delenv("POSTGRES_DSN")
    assert reimport.main() == 1
    assert "POSTGRES_DSN is not set" in capsys.readouterr().err


def test_postgres_down_keeps_the_rows(spill, monkeypatch, capsys):
    monkeypatch.setenv("POSTGRES_DSN", "postgresql://nobody@127.0.0.1:1/none")
    write(spill, entry("t1"))
    before = spill.read_bytes()
    assert reimport.main() == 1
    assert spill.read_bytes() == before
    assert "run it again" in capsys.readouterr().err


def test_writer_that_opened_the_file_before_the_rename_uses_the_new_one(spill, monkeypatch):
    write(spill, entry("t1"))
    claimed = Path(f"{spill}.claimed-1")
    real = fcntl.flock

    def flock(fd, op):
        if not claimed.exists():
            spill.rename(claimed)  # the import claims the file between open and flock
        real(fd, op)

    monkeypatch.setattr(ledger.fcntl, "flock", flock)
    write(spill, entry("t2"))
    assert [json.loads(line)["txn_id"] for line in claimed.open()] == ["t1"]
    assert [json.loads(line)["txn_id"] for line in spill.open()] == ["t2"]


def test_rows_are_still_spilled_where_locks_are_unsupported(spill, monkeypatch):
    def flock(fd, op):
        raise OSError("not supported")

    monkeypatch.setattr(ledger.fcntl, "flock", flock)
    write(spill, entry("t1"))
    assert json.loads(spill.read_text())["txn_id"] == "t1"


# --- With Postgres -----------------------------------------------------------


@needs_postgres
def test_import_then_run_again(spill, capsys):
    write(spill, entry("t1"), entry("t2", features=None, score=None))
    content = spill.read_bytes()
    assert reimport.main() == 0
    assert "2 inserted, 0 already existed, 0 rejected" in capsys.readouterr().out
    row = dict(sql("SELECT * FROM auth_ledger WHERE txn_id = 't1'")[0])
    assert (row["card_id"], float(row["amount"]), json.loads(row["reasons"])) == (CARD, 12.34, ["r"])
    assert others(spill) == []

    assert reimport.main() == 0
    assert "nothing to import" in capsys.readouterr().out
    spill.write_bytes(content)
    assert reimport.main() == 0
    assert "0 inserted, 2 already existed, 0 rejected" in capsys.readouterr().out
    assert txn_ids() == ["t1", "t2"]


@needs_postgres
def test_duplicates_are_counted_per_caller(spill, capsys):
    old = entry("t1")  # spilled before entries had a caller
    write(spill, old, entry("t1", caller="a"), entry("t1", caller="b"), entry("t1", caller="a"), old)
    assert reimport.main() == 0
    assert "3 inserted, 2 already existed, 0 rejected" in capsys.readouterr().out
    assert callers() == [("a", "t1"), ("b", "t1"), ("unknown", "t1")]


@needs_postgres
def test_bad_rows_go_to_the_rejects_file(spill, capsys):
    bad = [
        b'{"txn_id": "torn", "card_id": "' + CARD.encode(),
        b"[1, 2]",
        b"\xff\xfe",
        b'{"txn_id": "no-other-fields"}',
        json.dumps(entry("null-card", card_id=None)).encode(),
        json.dumps(entry("wrong-type", amount=CARD)).encode(),
        json.dumps(entry("too-big", amount=1e12)).encode(),
        json.dumps(entry("nul-byte", reasons=["\0"])).encode(),
        *(json.dumps(entry("bad-caller", caller=c)).encode() for c in (None, "", 7, ["a"], "a\0b", "\ud800")),
    ]
    good = [json.dumps(entry(f"t{i}")).encode() for i in range(len(bad))]
    spill.write_bytes(b"".join(g + b"\n" + b + b"\n" for g, b in zip(good, bad, strict=True)))
    assert reimport.main() == 2
    out = capsys.readouterr()
    assert f"{len(bad)} inserted, 0 already existed, {len(bad)} rejected" in out.out
    assert CARD not in out.out + out.err
    assert txn_ids() == sorted(f"t{i}" for i in range(len(bad)))
    (rejects,) = spill.parent.glob("*.rejected-*")
    assert sorted(rejects.read_bytes().splitlines()) == sorted(bad)
    assert rejects.stat().st_mode & 0o777 == 0o600
    assert others(spill) == ["spill.jsonl.rejected"]


@needs_postgres
def test_crash_midway_is_resumed(spill, monkeypatch, capsys):
    monkeypatch.setattr(reimport, "BATCH", 2)
    write(spill, *(entry(f"t{i}") for i in range(5)))
    real, calls = reimport.insert, []

    async def insert(con, rows, rejects):
        calls.append(rows)
        if len(calls) == 2:
            raise ConnectionError(CARD)
        return await real(con, rows, rejects)

    monkeypatch.setattr(reimport, "insert", insert)
    assert reimport.main() == 1
    assert CARD not in capsys.readouterr().err
    assert txn_ids() == ["t0", "t1"] and others(spill) == ["spill.jsonl.claimed"]

    write(spill, entry("t5"))  # the gateway spills more before the next run
    assert reimport.main() == 0
    out = capsys.readouterr().out
    assert "3 inserted, 2 already existed" in out and "1 inserted, 0 already existed" in out
    assert txn_ids() == [f"t{i}" for i in range(6)] and others(spill) == []


@needs_postgres
def test_crash_before_delete_does_not_duplicate_rejects(spill, monkeypatch):
    write(spill, entry("t1"), entry("bad", card_id=None))

    def unlink(self):
        raise OSError("crash")

    with monkeypatch.context() as m:
        m.setattr(Path, "unlink", unlink)
        assert reimport.main() == 1
    assert reimport.main() == 2
    (rejects,) = spill.parent.glob("*.rejected-*")
    assert len(rejects.read_text().splitlines()) == 1
    assert txn_ids() == ["t1"]


@needs_postgres
def test_a_table_problem_stops_the_import_instead_of_rejecting_every_row(spill):
    write(spill, entry("t0"))
    assert reimport.main() == 0
    sql("ALTER TABLE auth_ledger DROP COLUMN card_id")
    write(spill, entry("t1"))
    assert reimport.main() == 1
    assert others(spill) == ["spill.jsonl.claimed"]


@needs_postgres
def test_import_waits_for_a_writer_already_in_the_old_file(spill):
    write(spill, entry("t1"))
    fd = ledger.open_spill(spill)
    codes = []
    t = threading.Thread(target=lambda: codes.append(reimport.main()))
    t.start()
    deadline = time.monotonic() + 10
    while spill.exists() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert not spill.exists()  # renamed; the writer still holds the old file
    os.write(fd, json.dumps(entry("t2")).encode() + b"\n")
    os.close(fd)
    t.join(10)
    assert codes == [0] and txn_ids() == ["t1", "t2"]


def spill_until(stop, path, worker, counts):
    lg = Ledger(spill=path)
    n = 0
    while not stop.is_set():
        lg._spill_rows([entry(f"w{worker}-{n:06}")])
        n += 1
        time.sleep(0.0005)  # slower than the import, or the backlog would keep growing
    counts.put((worker, n))


@needs_postgres
def test_no_row_is_lost_while_workers_keep_spilling(spill):
    # The writers stop only after several imports have claimed a file from under them, so the
    # overlap doesn't depend on how fast this machine is.
    ctx = multiprocessing.get_context("spawn")
    stop, counts = ctx.Event(), ctx.Queue()
    workers = [ctx.Process(target=spill_until, args=(stop, spill, w, counts), daemon=True) for w in range(3)]
    for p in workers:
        p.start()
    try:
        overlapping = 0
        deadline = time.monotonic() + 30
        while overlapping < 5 and time.monotonic() < deadline:
            if spill.exists():
                assert reimport.main() == 0
                overlapping += 1
            time.sleep(0.02)
    finally:
        stop.set()
    written = dict(counts.get(timeout=10) for _ in workers)
    for p in workers:
        p.join(10)
    assert [p.exitcode for p in workers] == [0, 0, 0]
    assert overlapping == 5
    assert reimport.main() == 0
    assert txn_ids() == sorted(f"w{w}-{i:06}" for w, n in written.items() for i in range(n))
    assert others(spill) == []


@needs_postgres
def test_only_one_import_runs_at_a_time(spill, capsys):
    write(spill, entry("t1"))
    with open(f"{spill}.lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        assert reimport.main() == 1
    assert "another import is running" in capsys.readouterr().err
    assert spill.exists()
