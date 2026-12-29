"""Each caller has its own transaction IDs, while fraud signals stay shared between callers."""

import itertools
import json
import re
import time

import pytest
import redis

from gateway.auth import NAME
from gateway.schemas import CALLER_SEPARATOR, ID_PATTERN, scoped_id
from tests.test_api import txn
from tests.test_auth import apikey, digest, start
from tests.test_reliability import TS, make_client, post

NAMES = ["shop", "shop-a", "shop.a", "batch"]
API_KEYS = ",".join(f"{name}:{digest('key-' + name)}" for name in NAMES) + f",shop:{digest('key-shop-old')}"


def as_caller(name, **headers):
    return {"X-API-Key": f"key-{name}", **headers}


@pytest.fixture
def client(redis_url):
    with make_client(redis_url, allow_anonymous=False, api_keys=API_KEYS) as c:
        yield c


def ledger_rows(c, n):
    rows, deadline = c.app.state.pipeline.ledger.rows, time.time() + 2
    while len(rows) < n and time.time() < deadline:
        time.sleep(0.01)
    assert len(rows) == n
    return rows


def decided(r):
    assert r.status_code == 200, r.text
    return r.json()["replayed"] is False


# --- Idempotency -------------------------------------------------------------


def test_the_same_txn_id_with_different_bodies_is_decided_for_both(client):
    assert decided(post(client, txn("t"), **as_caller("shop")))
    assert decided(post(client, txn("t", amount=7, card_id="c2"), **as_caller("batch")))
    assert [(r["caller"], r["amount"]) for r in ledger_rows(client, 2)] == [("shop", 42.5), ("batch", 7)]


def test_the_same_body_from_two_callers_is_two_decisions_and_own_retries_replay(client):
    first = post(client, txn("t"), **as_caller("shop"))
    other = post(client, txn("t", country="IN"), **as_caller("batch"))
    assert decided(first) and decided(other)
    assert first.json()["txn_id"] == other.json()["txn_id"] == "t"
    for name, original in (("shop", first), ("batch", other)):
        assert post(client, txn("t"), **as_caller(name)).json() == {**original.json(), "replayed": True}
        assert post(client, txn("t", amount=1), **as_caller(name)).status_code == 422
    ledger_rows(client, 2)


def test_a_rotated_key_keeps_the_scope(client):
    headers = {"idempotency-key": "K"}
    first = post(client, txn("t"), **as_caller("shop-old", **headers))
    assert decided(first)
    assert post(client, txn("t"), **as_caller("shop", **headers)).json() == {**first.json(), "replayed": True}
    assert post(client, txn("t2"), **as_caller("shop", **headers)).status_code == 422


def test_an_idempotency_key_is_separate_per_caller(client):
    headers = {"idempotency-key": "K"}
    assert decided(post(client, txn("t1"), **as_caller("shop", **headers)))
    assert decided(post(client, txn("t2"), **as_caller("batch", **headers)))
    assert post(client, txn("t3"), **as_caller("batch", **headers)).status_code == 422


def test_a_refused_or_failed_request_releases_only_its_own_claim(client, redis_url):
    assert decided(post(client, txn("t"), **as_caller("shop")))
    real = client.app.state.pipeline.decide

    async def fail(*_):
        raise RuntimeError("boom")

    client.app.state.pipeline.decide = fail
    assert post(client, txn("t"), **as_caller("batch")).status_code == 500
    client.app.state.pipeline.decide = real
    assert redis.Redis.from_url(redis_url).keys("idem:txn:*") == [b"idem:txn:shop/t"]
    assert post(client, txn("t"), **as_caller("shop")).json()["replayed"] is True
    assert decided(post(client, txn("t"), **as_caller("batch")))


def test_ids_that_imitate_another_scope_do_not_collide(client):
    # Joined with '-', '.' or ':' instead of the separator, some of these pairs would be the same.
    pairs = [("shop", "a-t"), ("shop-a", "t"), ("shop", "a.t"), ("shop.a", "t"), ("shop", "a:t"), ("batch", "shop:t")]
    for i, (name, txn_id) in enumerate(pairs):
        assert decided(post(client, txn(txn_id, amount=i + 1, card_id=f"c{i}"), **as_caller(name)))
    # A txn_id can't contain the separator, but the header can.
    assert post(client, txn("shop/t"), **as_caller("batch")).status_code == 422
    keys = [("shop", "k"), ("batch", "shop/k"), ("batch", "/shop/k"), ("shop", "shop/k"), ("shop", "/k")]
    for i, (name, key) in enumerate(keys):
        headers = as_caller(name, **{"idempotency-key": key})
        assert decided(post(client, txn(f"h{i}", card_id=f"h{i}"), **headers)), key


def test_the_separator_cannot_appear_in_a_name_an_id_or_a_window_member():
    assert not NAME.fullmatch(f"a{CALLER_SEPARATOR}b")
    assert not re.search(ID_PATTERN, f"a{CALLER_SEPARATOR}b")
    assert CALLER_SEPARATOR != "|"
    names = ["a", "b", "a-b", "a.b", "a_b"]
    ids = ["t", "a", "a/t", "/t", "b/t", "t/", "/", "", "b-t", ":t", "é|"]
    assert len({scoped_id(n, i) for n, i in itertools.product(names, ids)}) == len(names) * len(ids)


# --- Velocity ----------------------------------------------------------------


def test_the_same_txn_id_from_two_callers_counts_twice_on_the_card(client, redis_url):
    for i, name in enumerate(("shop", "batch")):
        assert decided(post(client, txn("t", ts=TS + i), **as_caller(name)))
    assert decided(post(client, txn("t3", ts=TS + 2), **as_caller("shop")))
    seen = [r["features"] for r in ledger_rows(client, 3)]
    assert [f["card_cnt_1h"] for f in seen] == [0, 1, 2]
    assert [f["merch_cnt_1h"] for f in seen] == [0, 1, 2]
    assert [f["is_new_merchant"] for f in seen] == [1, 0, 0]
    assert redis.Redis.from_url(redis_url).zcard("v:{c1}:z") == 3


def test_a_rescored_transaction_still_leaves_itself_out(client, redis_url):
    assert decided(post(client, txn("t0", ts=TS - 5), **as_caller("batch")))
    assert decided(post(client, txn("t"), **as_caller("shop")))
    redis.Redis.from_url(redis_url).delete("idem:txn:shop/t")  # as if the decision had not been stored
    assert decided(post(client, txn("t"), **as_caller("shop-old")))
    rows = ledger_rows(client, 3)
    assert rows[1]["features"] == rows[2]["features"]
    assert rows[1]["features"]["card_cnt_1h"] == 1


# --- Audit -------------------------------------------------------------------


def test_the_ledger_entry_has_the_caller_and_the_raw_id_but_no_key(client):
    post(client, txn("t"), **as_caller("shop-old"))
    post(client, txn("blocked", country="KP"), **as_caller("batch"))
    rows = ledger_rows(client, 2)
    assert [(r["caller"], r["txn_id"]) for r in rows] == [("shop", "t"), ("batch", "blocked")]
    assert "key-" not in json.dumps(rows) and digest("key-shop-old") not in json.dumps(rows)


def test_the_response_does_not_change(client):
    r = post(client, txn("t"), **as_caller("shop")).json()
    assert r["txn_id"] == "t" and "caller" not in r


def test_without_authentication_the_caller_is_anonymous(redis_url):
    with make_client(redis_url) as c:
        assert decided(post(c, txn("t"), **as_caller("shop")))
        assert post(c, txn("t")).json()["replayed"] is True
        assert ledger_rows(c, 1)[0]["caller"] == "anonymous"


# --- Reserved names ----------------------------------------------------------


@pytest.mark.parametrize("name", ["anonymous", "unknown"])
def test_reserved_names_are_refused(name):
    with pytest.raises(ValueError, match="API_KEYS entry 2.*reserved") as e:
        start(api_keys=f"ok:{digest('a')},{name}:{digest('b')}")
    assert digest("b") not in str(e.value)
    p = apikey(name)
    assert p.returncode == 2 and not p.stdout and "reserved" in p.stderr
