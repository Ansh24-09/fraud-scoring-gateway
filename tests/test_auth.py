"""Caller authentication, its configuration, and the event age default."""

import asyncio
import hashlib
import logging
import subprocess
import sys
import time

import pytest
from fastapi.testclient import TestClient
from prometheus_client import REGISTRY

from gateway.app import build_app
from gateway.config import ROOT, Settings
from tests.test_api import txn

DEAD_REDIS = "redis://127.0.0.1:1/0"
KEY, OLD_KEY, OTHER_KEY = "checkout-key-1", "checkout-key-0", "batch-key"
REFUSED = {"detail": "missing or invalid API key"}


def digest(key):
    return hashlib.sha256(key.encode()).hexdigest()


KEYS = f"checkout:{digest(KEY)},checkout:{digest(OLD_KEY)},batch.v2_x-1:{digest(OTHER_KEY)}"


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for name in ("API_KEYS", "ALLOW_ANONYMOUS", "MAX_EVENT_AGE_S"):
        monkeypatch.delenv(name, raising=False)


def make_client(url=DEAD_REDIS, **kw):
    args = dict(redis_url=url, postgres_dsn=None, feature_budget_ms=200, model_budget_ms=100, idempotency_budget_ms=200)
    args.update(kw)
    return TestClient(build_app(Settings(**args)), raise_server_exceptions=False)


def start(**kw):
    with make_client(**kw):
        pass


@pytest.fixture
def client():
    with make_client(api_keys=KEYS) as c:
        yield c


def post(c, headers, body=None):
    return c.post("/v1/authorize", json=body or txn(ts=time.time()), headers=headers)


def failures(reason):
    return REGISTRY.get_sample_value("fraud_auth_failures_total", {"reason": reason}) or 0


def requests_by(caller):
    return REGISTRY.get_sample_value("fraud_caller_requests_total", {"caller": caller}) or 0


# --- Requests ----------------------------------------------------------------


def test_valid_key_is_accepted_and_counted_by_name(redis_url):
    with make_client(redis_url, api_keys=KEYS) as c:
        before = requests_by("checkout"), requests_by("batch.v2_x-1")
        for i, key in enumerate((KEY, OLD_KEY, OTHER_KEY)):
            r = post(c, {"X-API-Key": key}, txn(f"a{i}", ts=time.time()))
            assert r.status_code == 200, r.text
        assert (requests_by("checkout"), requests_by("batch.v2_x-1")) == (before[0] + 2, before[1] + 1)


@pytest.mark.parametrize(
    ("headers", "reason"),
    [
        ([], "missing"),
        ([(b"x-api-key", b"")], "missing"),
        ([(b"x-api-key", b" \t ")], "missing"),
        ([(b"x-api-key", b"wrong")], "invalid"),
        ([(b"x-api-key", KEY.upper().encode())], "invalid"),
        ([(b"x-api-key", digest(KEY).encode())], "invalid"),
        ([(b"x-api-key", b"checkout")], "invalid"),
        ([(b"x-api-key", b"\xff\xfe\x80")], "invalid"),
        ([(b"x-api-key", "clé-\U0001f511".encode())], "invalid"),
        ([(b"x-api-key", b"a" * 1_000_000)], "invalid"),
        ([(b"x-api-key", KEY.encode()), (b"x-api-key", b"wrong")], "invalid"),
        ([(b"x-api-key", b"wrong"), (b"x-api-key", KEY.encode())], "invalid"),
        ([(b"x-api-key", KEY.encode()), (b"x-api-key", KEY.encode())], "invalid"),
        ([(b"authorization", b"Bearer " + KEY.encode())], "missing"),
    ],
    ids=lambda v: v if isinstance(v, str) else None,
)
def test_bad_keys_are_refused_alike(client, headers, reason):
    before = failures(reason)
    r = post(client, headers)
    assert r.status_code == 401
    assert r.json() == REFUSED
    assert r.headers["www-authenticate"] == "ApiKey"
    assert failures(reason) == before + 1


def test_refused_before_the_body_is_read_or_any_dependency_is_used(client):
    class Untouchable:
        def __getattr__(self, name):
            raise AssertionError(f"used {name}")

    async def receive():
        raise AssertionError("read the body")

    async def call(headers):
        sent = []

        async def send(message):
            sent.append(message)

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
            "headers": [(b"content-type", b"application/json"), (b"content-length", b"9999999999"), *headers],
        }
        await client.app(scope, receive, send)
        return sent[0]["status"]

    state = client.app.state
    real = state.pipeline, state.idem, state.redis
    state.pipeline = state.idem = state.redis = Untouchable()
    try:
        assert asyncio.run(call([])) == 401
        assert asyncio.run(call([(b"x-api-key", b"wrong")])) == 401
    finally:
        state.pipeline, state.idem, state.redis = real
    assert not state.pipeline.ledger.rows


def test_malformed_bodies_are_only_parsed_with_a_key(client):
    for body, status in ((b"{", 422), (b"[]", 422), (b"\xff", 400)):  # FastAPI answers 400 to undecodable bytes
        headers = {"content-type": "application/json"}
        assert client.post("/v1/authorize", content=body, headers=headers).status_code == 401
        assert client.post("/v1/authorize", content=body, headers={**headers, "X-API-Key": KEY}).status_code == status


def test_trailing_slash_does_not_skip_the_check(client):
    assert client.post("/v1/authorize/", json=txn(ts=time.time())).status_code == 401


def test_probes_and_metrics_need_no_key(client):
    post(client, {"X-API-Key": "s3cret-guess"})
    assert client.get("/healthz").status_code == 200
    r = client.get("/metrics")
    assert r.status_code == 200
    assert 'fraud_auth_failures_total{reason="invalid"}' in r.text
    assert "s3cret-guess" not in r.text


def test_keys_are_never_logged(caplog):
    caplog.set_level(logging.DEBUG)
    s = Settings(api_keys=KEYS)
    with make_client(api_keys=KEYS) as c:
        post(c, {"X-API-Key": KEY})
        post(c, {"X-API-Key": "s3cret-guess"})
    for secret in (KEY, "s3cret-guess", digest(KEY)):
        assert secret not in caplog.text
        assert secret not in repr(s)


@pytest.mark.parametrize("token", [None, "", "wrong", "secret2", b"\xff\xfe"])
def test_admin_token_is_still_checked_and_separate(token):
    headers = [(b"x-api-key", KEY.encode())]
    if token is not None:
        headers.append((b"x-admin-token", token if isinstance(token, bytes) else token.encode()))
    with make_client(api_keys=KEYS, admin_token="secret") as c:
        body = {"delay_ms": 0, "probability": 0}
        assert c.post("/admin/chaos", json=body, headers=headers).status_code == 403
        assert c.post("/admin/chaos", json=body, headers={"x-admin-token": "secret"}).status_code != 403


# --- Startup -----------------------------------------------------------------


def test_refuses_to_start_unconfigured_but_can_be_built():
    c = make_client()
    with pytest.raises(ValueError, match="API_KEYS.*ALLOW_ANONYMOUS"), c:
        pass


@pytest.mark.parametrize("blank", ["", "  "])
def test_blank_api_keys_count_as_unset(monkeypatch, blank):
    monkeypatch.setenv("API_KEYS", blank)
    with pytest.raises(ValueError, match="API_KEYS"):
        start()


def test_anonymous_mode_warns_and_counts_as_anonymous(monkeypatch, caplog):
    monkeypatch.setenv("ALLOW_ANONYMOUS", "true")
    before = requests_by("anonymous")
    with make_client() as c:
        assert post(c, {}).status_code == 200
        assert post(c, {"X-API-Key": "whatever"}, txn("t2", ts=time.time())).status_code == 200
    assert requests_by("anonymous") == before + 2
    assert any(r.levelno == logging.WARNING and "ALLOW_ANONYMOUS" in r.getMessage() for r in caplog.records)


def test_keys_and_anonymous_together_are_refused():
    with pytest.raises(ValueError, match="API_KEYS.*ALLOW_ANONYMOUS"):
        start(api_keys=KEYS, allow_anonymous=True)


@pytest.mark.parametrize(("raw", "value"), [("true", True), ("1", True), ("false", False), ("0", False)])
def test_allow_anonymous_values(monkeypatch, raw, value):
    monkeypatch.setenv("ALLOW_ANONYMOUS", raw)
    assert Settings().allow_anonymous is value


@pytest.mark.parametrize("raw", ["yes", "on", "2", "", "TRUE "])
def test_other_allow_anonymous_values_are_refused(monkeypatch, raw):
    monkeypatch.setenv("ALLOW_ANONYMOUS", raw)
    with pytest.raises(ValueError, match="ALLOW_ANONYMOUS"):
        start()


GOOD = f"ok:{digest('k')}"


@pytest.mark.parametrize(
    "entry",
    [
        "",
        "plaintext-secret",
        "plaintext-secret:",
        f":{digest('plaintext-secret')}",
        "name:plaintext-secret",
        f"plaintext-secret:{digest('x').upper()}",
        f"plaintext-secret:{digest('x')[:-1]}",
        f"plaintext-secret:{digest('x')}0",
        f"plaintext-secret:{digest('x')}:y",
        f"plaintext secret:{digest('x')}",
        f"plaintext-secrét:{digest('x')}",
    ],
)
def test_malformed_entries_are_refused_without_printing_them(entry):
    with pytest.raises(ValueError, match="API_KEYS entry 2") as e:
        start(api_keys=f"{GOOD},{entry}")
    assert "plaintext" not in str(e.value)
    assert digest("x")[:16] not in str(e.value).lower()


def test_one_digest_under_two_names_is_refused():
    with pytest.raises(ValueError, match="API_KEYS entry 2") as e:
        start(api_keys=f"{GOOD},other:{digest('k')}")
    assert digest("k") not in str(e.value)


def test_space_around_entries_is_ignored():
    with make_client(api_keys=f" a:{digest('ka')} ,\n b:{digest('kb')}\n") as c:
        assert post(c, {"X-API-Key": "kb"}).status_code == 200


def test_settings_check_fails_with_a_message_and_an_error_code(monkeypatch):
    def check():
        return subprocess.run([sys.executable, "-m", "gateway.auth"], cwd=ROOT, capture_output=True, text=True)

    p = check()
    assert p.returncode == 1 and "API_KEYS" in p.stderr and "Traceback" not in p.stderr
    monkeypatch.setenv("API_KEYS", KEYS)
    assert check().returncode == 0
    monkeypatch.setenv("MAX_EVENT_AGE_S", "soon")
    p = check()
    assert p.returncode == 1 and "MAX_EVENT_AGE_S" in p.stderr


# --- Key generator -----------------------------------------------------------


def apikey(*args, cwd=ROOT):
    return subprocess.run([sys.executable, "-m", "gateway.apikey", *args], cwd=cwd, capture_output=True, text=True)


def test_generated_key_works():
    p = apikey("checkout")
    assert p.returncode == 0, p.stderr
    entry = next(w for w in p.stdout.split() if w.startswith("checkout:"))
    key = next(w for w in p.stdout.split() if digest(w) == entry.split(":")[1])
    assert len(key) == 43 and p.stdout.count(key) == 1
    assert apikey("checkout").stdout != p.stdout
    with make_client(api_keys=entry) as c:
        assert post(c, {"X-API-Key": key}).status_code == 200


@pytest.mark.parametrize("args", [[], [""], ["a b"], ["a:b"], ["a,b"], ["é"], ["a\n"], ["a", "b"]])
def test_generator_refuses_bad_names(args):
    p = apikey(*args)
    assert p.returncode == 2 and not p.stdout


# --- Event age ---------------------------------------------------------------


@pytest.mark.parametrize("raw", [None, ""])
def test_events_older_than_five_minutes_are_refused_by_default(monkeypatch, raw):
    if raw is not None:
        monkeypatch.setenv("MAX_EVENT_AGE_S", raw)
    assert Settings().max_event_age_s == 300
    with make_client(allow_anonymous=True) as c:
        r = post(c, {}, txn("old", ts=time.time() - 310))
        assert r.status_code == 422 and r.json() == {"detail": "ts is too old"}
        assert post(c, {}, txn("recent", ts=time.time() - 280)).status_code == 200


def test_event_age_limit_can_be_set_or_turned_off(monkeypatch):
    monkeypatch.setenv("MAX_EVENT_AGE_S", "60.5")
    assert Settings().max_event_age_s == 60.5
    monkeypatch.setenv("MAX_EVENT_AGE_S", "off")
    assert Settings().max_event_age_s is None
    with make_client(allow_anonymous=True) as c:
        assert post(c, {}, txn("ancient", ts=1_767_300_000.0)).status_code == 200


def test_a_late_retry_gets_the_original_decision(redis_url):
    with make_client(redis_url, allow_anonymous=True, max_event_age_s=1) as c:
        body = txn("late", ts=time.time())
        first = post(c, {}, body).json()
        assert first["replayed"] is False
        time.sleep(1.1)
        assert post(c, {}, body).json() == {**first, "replayed": True}
        # Old and never decided: refused every time, and not left behind as "in flight".
        for _ in range(2):
            assert post(c, {}, txn("new", ts=time.time() - 5)).status_code == 422


@pytest.mark.parametrize("raw", ["-1", "nan", "inf", "-inf", "none", "5m"])
def test_bad_event_age_is_refused(monkeypatch, raw):
    monkeypatch.setenv("MAX_EVENT_AGE_S", raw)
    with pytest.raises(ValueError, match="MAX_EVENT_AGE_S"):
        start(allow_anonymous=True)
