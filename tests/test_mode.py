"""Watch mode: the real decision is recorded, but the caller is always told APPROVE."""

import logging
import subprocess
import sys

import pytest

from gateway.config import ROOT, Settings
from gateway.mode import answer
from tests.test_api import HAS_MODEL, txn
from tests.test_callers import ledger_rows
from tests.test_reliability import DEAD_REDIS, make_client, post

BLOCKED = {"country": "KP"}
ENFORCE_FIELDS = {"txn_id", "decision", "score", "path", "reasons", "model_version", "latency_ms", "replayed"}


def metric(c, name):
    return [float(line.rsplit(" ", 1)[1]) for line in c.get("/metrics").text.splitlines() if line.startswith(name)]


@pytest.fixture
def watch(redis_url):
    with make_client(redis_url, gateway_mode="watch") as c:
        yield c


@pytest.mark.parametrize("value", ["", "Watch", "shadow", "enforce ", "true"])
def test_any_other_mode_refuses_to_start(monkeypatch, value):
    monkeypatch.setenv("GATEWAY_MODE", value)
    with pytest.raises(ValueError, match="GATEWAY_MODE"):
        Settings()


def test_the_startup_check_of_the_image_catches_a_wrong_mode():
    env = {"GATEWAY_MODE": "wacth", "ALLOW_ANONYMOUS": "true"}
    r = subprocess.run([sys.executable, "-m", "gateway.auth"], cwd=ROOT, env=env, capture_output=True, text=True)
    assert r.returncode != 0 and "GATEWAY_MODE" in r.stderr


def test_enforce_is_the_default_and_its_response_is_unchanged(monkeypatch, redis_url):
    monkeypatch.delenv("GATEWAY_MODE", raising=False)
    with make_client(redis_url) as c:
        r = post(c, txn("t1", **BLOCKED)).json()
        assert set(r) == ENFORCE_FIELDS and r["decision"] == "DECLINE"
        assert set(post(c, txn("t1", **BLOCKED)).json()) == ENFORCE_FIELDS
        assert ledger_rows(c, 1)[0]["mode"] == "enforce"


@pytest.mark.parametrize("why", [BLOCKED, {"amount": 50_000}])
def test_watch_approves_hard_rules_and_records_the_real_decision(watch, why):
    series = 'fraud_decisions_total{decision="DECLINE",mode="watch",path="hard_rule"}'
    before = metric(watch, series)
    r = post(watch, txn("t1", **why)).json()
    assert set(r) == ENFORCE_FIELDS | {"mode", "would_decide"}
    assert (r["decision"], r["would_decide"], r["mode"], r["path"]) == ("APPROVE", "DECLINE", "watch", "hard_rule")
    (row,) = ledger_rows(watch, 1)
    assert (row["decision"], row["mode"]) == ("DECLINE", "watch") and "would_decide" not in row
    assert metric(watch, series) == [before[0] + 1]


def test_watch_never_blocks_whatever_the_path(redis_url):
    with make_client(redis_url, gateway_mode="watch", decline_threshold=0.0, review_threshold=0.0) as c:
        burst = [post(c, txn(f"v{i}", merchant_id=f"m{i}", ts=txn()["ts"] + i)).json() for i in range(12)]
    with make_client(DEAD_REDIS, gateway_mode="watch") as c:
        burst.append(post(c, txn("d", **BLOCKED)).json())
        burst.append(post(c, txn("e", amount=9000, country="US", mcc=8, channel="online")).json())
    assert {r["decision"] for r in burst} == {"APPROVE"}
    assert {"DECLINE", "REVIEW"} & {r["would_decide"] for r in burst}
    assert {"hard_rule", "degraded"} <= {r["path"] for r in burst}
    assert not HAS_MODEL or "model" in {r["path"] for r in burst}


def test_a_replay_in_the_same_mode_is_what_was_answered(watch):
    first = post(watch, txn("t1", **BLOCKED)).json()
    assert post(watch, txn("t1", **BLOCKED)).json() == {**first, "replayed": True}
    ledger_rows(watch, 1)


def test_a_decline_from_enforce_does_not_block_in_watch(redis_url):
    with make_client(redis_url) as c:
        assert post(c, txn("t1", **BLOCKED)).json()["decision"] == "DECLINE"
    with make_client(redis_url, gateway_mode="watch") as c:
        r = post(c, txn("t1", **BLOCKED)).json()
        assert (r["decision"], r["would_decide"], r["mode"], r["replayed"]) == ("APPROVE", "DECLINE", "watch", True)


def test_an_approval_given_in_watch_stands_after_a_switch_to_enforce(redis_url):
    with make_client(redis_url, gateway_mode="watch") as c:
        first = post(c, txn("t1", **BLOCKED)).json()
    with make_client(redis_url) as c:
        assert post(c, txn("t1", **BLOCKED)).json() == {**first, "replayed": True}
        assert post(c, txn("t2", **BLOCKED)).json()["decision"] == "DECLINE"


def test_answer_leaves_the_real_decision_alone():
    real = {"decision": "REVIEW"}
    assert answer(real, "enforce") is real
    assert answer(answer(real, "watch"), "watch") == {"decision": "APPROVE", "mode": "watch", "would_decide": "REVIEW"}
    assert real == {"decision": "REVIEW"}


@pytest.mark.parametrize(
    "mode,other,level", [("watch", "enforce", logging.WARNING), ("enforce", "watch", logging.INFO)]
)
def test_the_mode_is_visible(redis_url, caplog, mode, other, level):
    caplog.set_level(logging.INFO)
    with make_client(redis_url, gateway_mode=mode, admin_token="admin") as c:
        assert metric(c, f'fraud_gateway_mode{{mode="{mode}"}}') == [1]
        assert metric(c, f'fraud_gateway_mode{{mode="{other}"}}') == [0]
        assert c.get("/admin/status", headers={"x-admin-token": "admin"}).json()["mode"] == mode
    assert any(r.levelno == level and f"GATEWAY_MODE={mode}" in r.getMessage() for r in caplog.records)


def test_ledger_entries_have_their_own_id_and_the_time_that_was_sent(watch, monkeypatch):
    post(watch, txn("t1"))
    post(watch, txn("t2"))
    a, b = ledger_rows(watch, 2)
    assert a["decision_id"] != b["decision_id"] and a["ts"] == txn()["ts"]
