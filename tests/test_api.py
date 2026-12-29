import os
import time

import pytest
from fastapi.testclient import TestClient

from gateway.app import build_app
from gateway.config import ROOT, Settings

HAS_MODEL = (ROOT / "models" / "fraud_lgbm.onnx").exists()


def txn(i="t1", **kw):
    base = dict(
        txn_id=i,
        card_id="c1",
        merchant_id="m1",
        amount=42.5,
        mcc=1,
        country="IN",
        card_country="IN",
        channel="pos",
        ts=1_767_300_000.0,
    )
    base.update(kw)
    return base


def _client(redis_url, mode):
    s = Settings(
        redis_url=redis_url,
        admin_token="secret",
        breaker_min_calls=5,
        breaker_cooldown_s=60,
        postgres_dsn=None,
        model_execution=mode,
        allow_anonymous=True,
        max_event_age_s=None,
    )
    return TestClient(build_app(s))


@pytest.fixture
def client(redis_url):
    with _client(redis_url, "inline") as c:
        yield c


@pytest.fixture
def thread_client(redis_url):
    with _client(redis_url, "thread") as c:
        yield c


@pytest.mark.skipif(not HAS_MODEL, reason="run training first")
def test_normal_purchase_is_approved_by_model(client):
    r = client.post("/v1/authorize", json=txn())
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["decision"] == "APPROVE"
    assert body["path"] == "model"
    assert body["model_version"]


def test_sanctioned_country_is_hard_declined(client):
    r = client.post("/v1/authorize", json=txn(country="KP")).json()
    assert r["decision"] == "DECLINE" and r["path"] == "hard_rule"
    assert "sanctioned_country" in r["reasons"]


def test_amount_over_hard_limit_declined_even_if_model_would_approve(client):
    r = client.post("/v1/authorize", json=txn(amount=50_000)).json()
    assert r["decision"] == "DECLINE" and r["path"] == "hard_rule"


def test_velocity_hard_limit(client):
    last = None
    for i in range(10):
        last = client.post("/v1/authorize", json=txn(f"v{i}", merchant_id=f"m{i}", ts=1_767_300_000.0 + i)).json()
    assert last["path"] == "hard_rule" and "velocity_hard_limit" in last["reasons"]


def test_idempotent_retry_returns_same_answer(client):
    first = client.post("/v1/authorize", json=txn("dup")).json()
    again = client.post("/v1/authorize", json=txn("dup")).json()
    assert again["replayed"] is True
    assert again["decision"] == first["decision"] and again["score"] == first["score"]


def test_idempotency_key_reuse_with_different_body_rejected(client):
    client.post("/v1/authorize", json=txn("k1"))
    r = client.post("/v1/authorize", json=txn("k1", amount=999.0))
    assert r.status_code == 422


@pytest.mark.skipif(not HAS_MODEL, reason="run training first")
def test_inline_slow_model_trips_breaker(client):
    client.post("/admin/chaos", json={"delay_ms": 10, "probability": 1.0}, headers={"x-admin-token": "secret"})
    paths = [client.post("/v1/authorize", json=txn(f"i{i}", card_id=f"c{i}")).json()["path"] for i in range(8)]
    # The first calls still return the (late) model answer; once the breaker opens, rules take over.
    assert paths[:5] == ["model"] * 5
    assert paths[5:] == ["rules_fallback"] * 3
    assert client.app.state.pipeline.model_breaker.state.name == "open"


@pytest.mark.skipif(not HAS_MODEL, reason="run training first")
def test_slow_model_hard_timeout_then_breaker_opens(thread_client):
    client = thread_client
    client.post("/admin/chaos", json={"delay_ms": 50, "probability": 1.0}, headers={"x-admin-token": "secret"})
    paths = []
    for i in range(8):
        r = client.post("/v1/authorize", json=txn(f"s{i}", card_id=f"c{i}")).json()
        paths.append(r["path"])
        assert r["latency_ms"] < 40, "fallback must respect the budget, not wait for the model"
    assert set(paths) == {"rules_fallback"}
    assert client.app.state.pipeline.model_breaker.state.name == "open"


def test_chaos_requires_admin_token(client):
    r = client.post("/admin/chaos", json={"delay_ms": 50, "probability": 1.0})
    assert r.status_code == 403


def test_metrics_exposed(client):
    client.post("/v1/authorize", json=txn("mx"))
    text = client.get("/metrics").text
    assert "fraud_decision_seconds_bucket" in text
    assert "fraud_decisions_total" in text


def test_ledger_records_every_decision(client):
    client.post("/v1/authorize", json=txn("l1"))
    client.post("/v1/authorize", json=txn("l2", country="KP"))
    ledger = client.app.state.pipeline.ledger
    deadline = time.time() + 2
    while len(ledger.rows) < 2 and time.time() < deadline:
        time.sleep(0.02)
    ids = {r["txn_id"] for r in ledger.rows}
    assert {"l1", "l2"} <= ids


def test_feature_store_down_degrades_to_request_only_rules():
    s = Settings(redis_url="redis://localhost:6390/0", feature_budget_ms=5, postgres_dsn=None, allow_anonymous=True)
    app = build_app(s)
    with TestClient(app) as c:
        # Idempotency also needs Redis, so call the pipeline directly to isolate the feature path.
        import asyncio

        from gateway.schemas import AuthRequest

        resp = asyncio.run(c.app.state.pipeline.decide(AuthRequest(**txn("d1")), "anonymous"))
    assert resp["path"] == "degraded"


@pytest.mark.skipif(not os.getenv("TEST_POSTGRES_DSN"), reason="TEST_POSTGRES_DSN not set")
def test_postgres_ledger(redis_url):
    import asyncio

    import asyncpg

    dsn = os.environ["TEST_POSTGRES_DSN"]
    s = Settings(redis_url=redis_url, postgres_dsn=dsn, allow_anonymous=True, max_event_age_s=None)
    with TestClient(build_app(s)) as c:
        c.post("/v1/authorize", json=txn("pg1"))
        c.post("/v1/authorize", json=txn("pg1"))  # replay must not create a second row

    async def count():
        con = await asyncpg.connect(dsn)
        n = await con.fetchval("select count(*) from auth_ledger where txn_id='pg1'")
        await con.close()
        return n

    assert asyncio.run(count()) == 1


@pytest.mark.skipif(not os.getenv("TEST_POSTGRES_DSN"), reason="TEST_POSTGRES_DSN not set")
def test_concurrent_workers_create_schema_safely():
    """Several workers starting on a fresh database must not crash on CREATE TABLE."""
    import asyncio

    import asyncpg

    from gateway.ledger import PostgresLedger

    dsn = os.environ["TEST_POSTGRES_DSN"]

    async def run():
        con = await asyncpg.connect(dsn)
        await con.execute("DROP TABLE IF EXISTS auth_ledger")
        await con.close()
        ledgers = [PostgresLedger(dsn) for _ in range(6)]
        await asyncio.gather(*(lg.start() for lg in ledgers))
        await asyncio.gather(*(lg.close() for lg in ledgers))

    asyncio.run(run())
