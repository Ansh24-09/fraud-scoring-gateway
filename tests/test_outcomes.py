"""Recording outcomes, and comparing them with the ledger."""

import asyncio
import json
import os
import re
import time
import uuid
from datetime import UTC, datetime

import asyncpg
import pytest

from gateway import evaluate, offline, outcomes
from gateway.challenger import INSERT as CHALLENGER_INSERT
from gateway.challenger import SCHEMA as CHALLENGER_SCHEMA
from gateway.config import ROOT
from gateway.ledger import INSERT, ensure_schema, insert_args

DSN = os.getenv("TEST_POSTGRES_DSN")
needs_postgres = pytest.mark.skipif(not DSN, reason="TEST_POSTGRES_DSN not set")
CARD, DAY = "card-secret-9", 86_400
VERSION = json.loads((ROOT / "models/fraud_lgbm.json").read_text())["version"]
HEADER = "caller,txn_id,outcome,source,time\n"


def with_db(work):
    async def go():
        con = await asyncpg.connect(DSN)
        try:
            return await work(con)
        finally:
            await con.close()

    return asyncio.run(go())


def sql(query, *args):
    return [tuple(r) for r in with_db(lambda con: con.fetch(query, *args))]


@pytest.fixture
def db(monkeypatch):
    monkeypatch.setenv("POSTGRES_DSN", DSN)
    sql("DROP TABLE IF EXISTS auth_ledger")
    sql("DROP TABLE IF EXISTS txn_outcomes")
    sql("DROP TABLE IF EXISTS challenger_scores")


@pytest.fixture
def load(tmp_path):
    def run(text, header=HEADER):
        path = tmp_path / "outcomes.csv"
        path.write_text(header + text, encoding="utf-8")
        return outcomes.main([str(path)])

    return run


def decision(txn_id, verdict="APPROVE", age_days=70, **kw):
    e = dict(txn_id=txn_id, caller="shop", card_id=CARD, merchant_id="m1", amount=5.0, decision=verdict, mode="watch")
    e |= dict(
        ts=time.time() - age_days * DAY, path="model", score={"APPROVE": 0.001, "REVIEW": 0.1, "DECLINE": 0.9}[verdict]
    )
    e |= dict(reasons=[], features=None, model_version=VERSION, latency_ms=1.0, decision_id=str(uuid.uuid4()))
    return e | kw


def record(*entries):
    async def go(con):
        await ensure_schema(con)
        await con.executemany(INSERT, [insert_args(e) for e in entries])

    with_db(go)


def current():
    return dict((r[1], r[2]) for r in sql(outcomes.CURRENT))


# --- Loading -----------------------------------------------------------------


@needs_postgres
def test_load_is_idempotent_and_the_latest_correction_counts(db, load, capsys):
    first = "shop,t1,fraud,bank,2026-01-01T10:00:00Z\nshop,t2,Legitimate,support,1767300000\n"
    later = "shop,t1,legitimate,support,2026-02-01T10:00:00+05:30\n"
    assert load(first) == 0 and "2 added, 0 already known, 0 refused" in capsys.readouterr().out
    assert load(first) == 0 and "0 added, 2 already known, 0 refused" in capsys.readouterr().out
    assert load(later) == 0 and current() == {"t1": "legitimate", "t2": "legitimate"}
    assert load(first) == 0 and current()["t1"] == "legitimate"  # an old file can't undo the correction
    history = sql("SELECT outcome, source FROM txn_outcomes WHERE txn_id = 't1' ORDER BY id")
    assert history == [("fraud", "bank"), ("legitimate", "support")]


@needs_postgres
def test_a_correction_loaded_before_the_original_still_counts(db, load):
    assert load("shop,t1,legitimate,s,2026-02-01T00:00:00Z\n") == 0
    assert load("shop,t1,chargeback,s,2026-01-01T00:00:00Z\n") == 0
    assert current() == {"t1": "legitimate"}


@needs_postgres
def test_bad_lines_are_named_without_their_content(db, load, capsys):
    tomorrow = datetime.fromtimestamp(time.time() + DAY, UTC).isoformat()
    bad = [
        f"shop,{CARD} x,fraud,bank,2026-01-01T00:00:00Z",
        f"shop,t,{CARD},bank,2026-01-01T00:00:00Z",
        f"shop,t,fraud,bank,{CARD}",
        "shop,t,fraud,bank,2026-01-01T00:00:00",  # no time zone
        f"shop,t,fraud,bank,{tomorrow}",
        ",t,fraud,bank,2026-01-01T00:00:00Z",
        "shop,t,fraud,,2026-01-01T00:00:00Z",
        "shop,t",
        "shop,t,fraud,bank,nan",
    ]
    assert load("shop,good,fraud,bank,2026-01-01T00:00:00Z\n" + "\n".join(bad) + "\n") == 2
    out = capsys.readouterr()
    assert f"1 added, 0 already known, {len(bad)} refused" in out.out
    assert re.findall(r"line (\d+)", out.err) == [str(i) for i in range(3, 3 + len(bad))]
    assert CARD not in out.out + out.err


@needs_postgres
def test_files_that_cannot_be_read(db, load, capsys, tmp_path):
    assert load("", header="caller,txn_id\n") == 1
    assert "lacks outcome, source, time" in capsys.readouterr().err
    assert outcomes.main([str(tmp_path / "none.csv")]) == 1
    assert load("shop,t1,fraud,bank,1767300000\n", header="\ufeff" + HEADER) == 0  # as Excel saves it


def test_commands_need_a_database(monkeypatch, capsys, tmp_path):
    monkeypatch.delenv("POSTGRES_DSN", raising=False)
    assert evaluate.main([]) == 1 and "POSTGRES_DSN is not set" in capsys.readouterr().err
    monkeypatch.setenv("POSTGRES_DSN", "postgresql://nobody:hunter2@127.0.0.1:1/none")
    assert evaluate.main([]) == 1 and "hunter2" not in capsys.readouterr().err


# --- Evaluation --------------------------------------------------------------


@pytest.mark.parametrize("hits,n,expected", [(0, 10, (0, 0.2775)), (10, 10, (0.7225, 1)), (50, 100, (0.4038, 0.5962))])
def test_wilson(hits, n, expected):
    assert offline.wilson(hits, n) == pytest.approx(expected, abs=1e-4)
    assert offline.wilson(0, 0) == (0, 1)


def section(out, start):
    return re.sub(r" +", " ", out[out.index(start) :].split("\n\n")[0])


@needs_postgres
def test_report(db, load, capsys):
    t = "2026-12-01T00:00:00Z"
    cases = [
        ("DECLINE", "fraud", 3),
        ("DECLINE", "legitimate", 1),
        ("REVIEW", "chargeback", 2),
        ("REVIEW", "legitimate", 2),
    ]
    cases += [("APPROVE", "fraud", 5), ("APPROVE", "legitimate", 12), ("APPROVE", None, 4)]
    entries, lines = [], ""
    for i, (verdict, outcome, n) in enumerate(cases):
        for j in range(n):
            entries.append(decision(f"t{i}-{j}", verdict))
            lines += f"shop,t{i}-{j},{outcome},bank,{t}\n" if outcome else ""
    # The gateway declined these, but not because of the model.
    entries.append(decision("hard", "DECLINE", path="hard_rule", score=None, model_version=None))
    lines += f"shop,hard,fraud,bank,{t}\nother,t0-0,legitimate,bank,{t}\n"  # the second is another caller's
    record(*entries)
    assert load(lines) == 0
    capsys.readouterr()

    assert evaluate.main([]) == 0
    out = capsys.readouterr().out
    assert "watch mode (decisions recorded only, every caller got APPROVE): 30 transactions" in out
    assert "26: 9 fraud, 2 chargeback, 15 legitimate" in out and "no outcome yet 4 (13.3%)" in re.sub(" +", " ", out)
    gateway = section(out, "  Gateway")
    assert re.findall(r"\d+/\d+", gateway) == ["6/9", "6/11", "3/15", "4/5", "4/11", "1/15"]
    assert "66.7% (95% CI 35.4% to 87.9%; 6/9)" in gateway
    assert re.findall(r"\d+/\d+", section(out, "  Model")) == ["5/8", "5/10", "3/15", "3/4", "3/10", "1/15"]
    assert "only 11 transactions with the outcome fraud" in out
    assert CARD not in out and "t0-0" not in out

    assert evaluate.main(["--chargebacks", "exclude"]) == 0
    assert "4/7" in section(capsys.readouterr().out, "  Gateway")


@needs_postgres
def test_the_live_thresholds_are_used_for_the_model(db, load, capsys, monkeypatch):
    record(decision("t1", "REVIEW"), decision("t2", "DECLINE", model_version="older"))
    load("shop,t1,fraud,bank,1767300000\nshop,t2,fraud,bank,1767300000\n")
    monkeypatch.setenv("DECLINE_THRESHOLD", "0.05")
    capsys.readouterr()
    assert evaluate.main([]) == 0
    out = capsys.readouterr().out
    assert "decline 0.05" in out
    assert re.findall(r"\d+/\d+", section(out, "  Model"))[-1] == "1/1"  # t1 only, now over the threshold
    assert re.findall(r"\d+/\d+", section(out, "  Gateway"))[-2:] == ["1/1", "1/2"]  # as recorded


@needs_postgres
def test_the_first_of_several_decisions_counts(db, load, capsys):
    record(
        decision("t1", "DECLINE", age_days=69),  # reached Postgres first, from a spill file say
        decision("t1", "APPROVE", age_days=70),
        decision("t2", "REVIEW"),
    )
    load("shop,t1,fraud,bank,1767300000\n")
    capsys.readouterr()
    assert evaluate.main([]) == 0
    out = capsys.readouterr().out
    assert "2 transactions" in out and "decided more than once 1; the first decision counts" in re.sub(" +", " ", out)
    assert re.findall(r"\d+/\d+", section(out, "  Gateway")) == ["0/1", "0/1"]


@needs_postgres
def test_modes_are_reported_apart_and_recent_transactions_warned_about(db, load, capsys):
    record(
        decision("t1", "DECLINE", age_days=1), decision("t2", "DECLINE", mode="enforce"), decision("t3", age_days=400)
    )
    assert evaluate.main([]) == 0
    out = capsys.readouterr().out
    assert "No outcomes have been loaded yet" in out
    enforce, watch = out.split("\nwatch mode")
    assert "enforce mode (decisions applied): 1 trans" in enforce and "declined payments were stopped" in enforce
    assert "): 1 transactions" in watch and "1 of 1 transactions are less than 60 days old" in watch
    assert evaluate.main(["--skip-days", "60"]) == 0
    assert "\nwatch mode" not in capsys.readouterr().out


@needs_postgres
def test_challenger_is_compared_on_the_same_transactions(db, load, capsys):
    a, b, c = decision("t1", "APPROVE"), decision("t2", "DECLINE"), decision("t3", "DECLINE")
    record(a, b, c)

    async def go(con):
        await con.execute(CHALLENGER_SCHEMA)
        ids = [a["decision_id"], b["decision_id"]]
        await con.execute(CHALLENGER_INSERT, ids, "next-1", [0.9, 0.9], ["DECLINE", "DECLINE"])

    with_db(go)
    load("".join(f"shop,t{i},fraud,bank,1767300000\n" for i in (1, 2, 3)))
    capsys.readouterr()
    assert evaluate.main([]) == 0
    part = section(capsys.readouterr().out, "  Challenger next-1")
    assert "2 transactions scored by both, 1 decided differently" in part
    assert "1/2" in part.split(" challenger next-1")[0] and "2/2" in part.split(" challenger next-1")[1]


@needs_postgres
def test_empty_or_missing_ledger(db, capsys):
    assert evaluate.main([]) == 1 and "no auth_ledger table yet" in capsys.readouterr().err
    record()
    assert evaluate.main([]) == 0 and "There are none" in capsys.readouterr().out
    sql("ALTER TABLE auth_ledger DROP COLUMN mode")
    assert evaluate.main([]) == 1 and "from an older version" in capsys.readouterr().err
