"""Overload: extra requests are refused at once instead of queueing for seconds."""

import asyncio
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
import redis
from prometheus_client import REGISTRY

from gateway.config import Settings
from tests.test_api import txn
from tests.test_auth import KEY, KEYS
from tests.test_reliability import make_client, post


def shed():
    return REGISTRY.get_sample_value("fraud_shed_total")


class Held:
    """Keeps requests inside the pipeline until released."""

    def __init__(self, client):
        self.pipeline = client.app.state.pipeline
        self.real = self.pipeline.decide
        self.entered = threading.Semaphore(0)
        self.go = threading.Event()
        self.pipeline.decide = self.decide

    async def decide(self, *args):
        self.entered.release()
        while not self.go.is_set():
            await asyncio.sleep(0.005)
        return await self.real(*args)


def test_extra_requests_are_refused_quickly_and_leave_no_trace(redis_url):
    with make_client(redis_url, max_concurrent_requests=2) as c, ThreadPoolExecutor() as pool:
        held, before = Held(c), shed()
        busy = [pool.submit(post, c, txn(f"b{i}")) for i in range(2)]
        for _ in busy:
            assert held.entered.acquire(timeout=5)
        t = time.perf_counter()
        r = post(c, txn("extra"))
        assert time.perf_counter() - t < 0.5
        assert r.status_code == 503 and r.headers["retry-after"] == "1"
        assert r.json() == {"detail": "overloaded, try again"}
        assert shed() == before + 1
        assert not redis.Redis.from_url(redis_url).exists("idem:txn:anonymous/extra")
        assert c.get("/healthz").status_code == 200 and c.get("/metrics").status_code == 200

        held.go.set()
        assert [f.result().status_code for f in busy] == [200, 200]
        again = post(c, txn("extra"))
        assert again.status_code == 200 and again.json()["replayed"] is False


def test_a_failed_request_gives_its_slot_back(redis_url):
    with make_client(redis_url, max_concurrent_requests=1) as c:
        real = c.app.state.pipeline.decide

        async def fail(*_):
            raise RuntimeError("boom")

        c.app.state.pipeline.decide = fail
        assert [post(c, txn(f"f{i}")).status_code for i in range(3)] == [500] * 3
        c.app.state.pipeline.decide = real
        assert post(c, txn("ok")).status_code == 200
        assert post(c, txn("ok", amount=1)).status_code == 422  # reused txn_id
        assert post(c, txn("ok2")).status_code == 200


def test_a_wrong_key_is_still_401_when_overloaded(redis_url):
    with make_client(redis_url, max_concurrent_requests=1, allow_anonymous=False, api_keys=KEYS) as c:
        with ThreadPoolExecutor() as pool:
            held = Held(c)
            busy = pool.submit(post, c, txn("b"), **{"X-API-Key": KEY})
            assert held.entered.acquire(timeout=5)
            assert post(c, txn("x"), **{"X-API-Key": "wrong"}).status_code == 401
            assert post(c, txn("y"), **{"X-API-Key": KEY}).status_code == 503
            held.go.set()
            assert busy.result().status_code == 200


def test_a_slow_upload_does_not_use_up_a_slot(redis_url):
    """Otherwise one caller could block the others by sending bodies slowly."""
    with make_client(redis_url, max_concurrent_requests=1) as c, ThreadPoolExecutor() as pool:
        started, finish = threading.Event(), threading.Event()

        async def call():
            async def receive():
                started.set()
                while not finish.is_set():
                    await asyncio.sleep(0.005)
                return {"type": "http.disconnect"}

            async def send(_):
                pass

            scope = {
                "type": "http",
                "asgi": {"version": "3.0"},
                "http_version": "1.1",
                "method": "POST",
                "scheme": "http",
                "path": "/v1/authorize",
                "raw_path": b"/v1/authorize",
                "root_path": "",
                "query_string": b"",
                "headers": [(b"content-type", b"application/json"), (b"content-length", b"100")],
            }
            try:
                await c.app(scope, receive, send)
            except Exception:
                pass  # the client went away

        slow = pool.submit(c.portal.call, call)
        assert started.wait(5)
        assert post(c, txn("fast")).status_code == 200
        finish.set()
        slow.result(timeout=5)


@pytest.mark.parametrize("raw", ["0", "-1"])
def test_a_limit_below_one_is_refused(monkeypatch, raw):
    monkeypatch.setenv("MAX_CONCURRENT_REQUESTS", raw)
    with pytest.raises(ValueError, match="MAX_CONCURRENT_REQUESTS"):
        Settings()


def test_the_default_limit(monkeypatch):
    monkeypatch.delenv("MAX_CONCURRENT_REQUESTS", raising=False)
    assert Settings().max_concurrent_requests == 16
