"""Per-caller rate limit: off by default, checked after the key and before the body."""

import pytest
from fastapi import HTTPException
from prometheus_client import REGISTRY

from gateway.config import Settings
from gateway.ratelimit import RateLimiter
from tests.test_api import txn
from tests.test_auth import KEY, KEYS, OTHER_KEY, make_client, post


def limited(caller):
    return REGISTRY.get_sample_value("fraud_rate_limited_total", {"caller": caller})


class Clock:
    now = 1000.0

    def __call__(self):
        return self.now


def refused(limiter, caller="a"):
    """The Retry-After of a refusal, or None if the request was allowed."""
    try:
        limiter.check(caller)
    except HTTPException as e:
        assert e.status_code == 429
        return e.headers["Retry-After"]


def test_burst_then_steady_rate():
    clock = Clock()
    limiter = RateLimiter(["a", "b"], rps=2, burst=3, clock=clock)
    assert [refused(limiter) for _ in range(4)] == [None, None, None, "1"]
    assert refused(limiter, "b") is None  # callers don't share a bucket
    clock.now += 0.5  # one token at 2 per second
    assert [refused(limiter) for _ in range(2)] == [None, "1"]
    clock.now += 3600  # an idle caller saves up no more than the burst
    assert [refused(limiter) for _ in range(4)] == [None, None, None, "1"]


def test_retry_after_is_long_enough():
    clock = Clock()
    limiter = RateLimiter(["a"], rps=0.125, burst=1, clock=clock)
    assert [refused(limiter), refused(limiter)] == [None, "8"]
    clock.now += 8
    assert refused(limiter) is None


@pytest.mark.parametrize(("rps", "burst"), [(0.2, 1), (1, 1), (2.5, 3), (100, 100)])
def test_the_default_burst_is_one_second_of_requests(rps, burst):
    limiter = RateLimiter(["a"], rps=rps, clock=Clock())
    assert [refused(limiter) is None for _ in range(burst + 1)] == [True] * burst + [False]


def test_a_limited_caller_gets_429_and_others_are_served():
    with make_client(api_keys=KEYS, rate_limit_rps=0.01, rate_limit_burst=2) as c:
        assert limited("checkout") is not None and limited("batch.v2_x-1") is not None  # exported before the first one
        before = limited("checkout")
        # A 422 costs a token too: parsing is work.
        assert post(c, {"X-API-Key": KEY}).status_code == 200
        assert post(c, {"X-API-Key": KEY}, {"bad": 1}).status_code == 422
        r = post(c, {"X-API-Key": KEY}, txn("x"))
        assert r.status_code == 429 and int(r.headers["retry-after"]) > 1
        assert r.json() == {"detail": "rate limit exceeded, slow down"}
        assert limited("checkout") == before + 1
        assert post(c, {"X-API-Key": OTHER_KEY}).status_code == 200
        for _ in range(5):  # wrong keys are refused as such and use up nobody's tokens
            assert post(c, {"X-API-Key": "wrong"}).status_code == 401
        assert c.get("/healthz").status_code == 200


def test_off_by_default(monkeypatch):
    for name in ("RATE_LIMIT_RPS", "RATE_LIMIT_BURST"):
        monkeypatch.delenv(name, raising=False)
    assert Settings().rate_limit_rps is None
    limiter = RateLimiter(["a"], None)
    assert not any(refused(limiter) for _ in range(10_000))


def test_settings(monkeypatch):
    monkeypatch.setenv("RATE_LIMIT_RPS", "250.5")
    monkeypatch.setenv("RATE_LIMIT_BURST", "40")
    assert (Settings().rate_limit_rps, Settings().rate_limit_burst) == (250.5, 40)
    monkeypatch.setenv("RATE_LIMIT_BURST", "")
    assert Settings().rate_limit_burst is None
    for blank in ("", "off"):
        monkeypatch.setenv("RATE_LIMIT_RPS", blank)
        assert Settings().rate_limit_rps is None


@pytest.mark.parametrize(
    ("name", "raw"),
    [("RATE_LIMIT_RPS", v) for v in ("0", "-1", "nan", "inf", "lots")]
    + [("RATE_LIMIT_BURST", v) for v in ("0", "-1", "1.5", "lots")],
)
def test_bad_settings_are_refused(monkeypatch, name, raw):
    monkeypatch.setenv(name, raw)
    with pytest.raises(ValueError, match=name):
        Settings()
