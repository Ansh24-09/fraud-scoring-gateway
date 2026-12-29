"""Bodies that are too large or too slow, over a real socket to a real uvicorn."""

import json
import socket
import threading
import time

import pytest
import uvicorn
from prometheus_client import REGISTRY

from gateway.app import build_app
from gateway.config import Settings
from tests.test_api import txn
from tests.test_auth import DEAD_REDIS, KEY, KEYS

LIMIT = 2000
AUTH = f"X-API-Key: {KEY}\r\n"
ROUTES = [("/v1/authorize", AUTH), ("/admin/chaos", "X-Admin-Token: secret\r\n")]


def refused(reason):
    return REGISTRY.get_sample_value("fraud_body_refused_total", {"reason": reason}) or 0


@pytest.fixture(scope="module")
def port():
    s = Settings(
        redis_url=DEAD_REDIS,
        postgres_dsn=None,
        api_keys=KEYS,
        allow_anonymous=False,
        admin_token="secret",
        max_body_bytes=LIMIT,
        body_timeout_s=0.5,
        max_event_age_s=300,
    )
    config = uvicorn.Config(build_app(s), port=0, loop="uvloop", http="httptools", log_level="warning")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run)
    thread.start()
    try:
        deadline = time.time() + 10
        while not server.started and time.time() < deadline:
            time.sleep(0.01)
        yield server.servers[0].sockets[0].getsockname()[1]
    finally:
        server.should_exit = True
        thread.join(10)


class Conn:
    def __init__(self, port):
        self.s = socket.create_connection(("127.0.0.1", port), timeout=5)
        self.f = self.s.makefile("rb")

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.f.close()
        self.s.close()

    def send(self, headers="", body=b"", path="/v1/authorize", auth=AUTH):
        head = f"POST {path} HTTP/1.1\r\nHost: x\r\nContent-Type: application/json\r\n{auth}{headers}\r\n"
        self.s.sendall(head.encode() + body)

    def response(self):
        status = int(self.f.readline().split()[1])
        headers = {}
        while (line := self.f.readline().strip()) != b"":
            k, v = line.decode().split(": ", 1)
            headers[k.lower()] = v
        return status, headers, self.f.read(int(headers["content-length"]))

    def closed(self):
        try:
            return self.f.read(1) == b""
        except ConnectionResetError:
            return True


def body_of(size):
    b = json.dumps(txn(ts=time.time(), pad="")).encode()
    return b[:-2] + b"x" * (size - len(b)) + b'"}'


def chunk(data):
    return b"%x\r\n%s\r\n" % (len(data), data)


def test_a_body_at_the_limit_is_accepted_and_the_connection_reused(port):
    with Conn(port) as c:
        for _ in range(2):
            body = body_of(LIMIT)
            assert len(body) == LIMIT
            c.send(f"Content-Length: {LIMIT}\r\n", body)
            status, headers, _ = c.response()
            assert status == 200 and "connection" not in headers
        c.send("Transfer-Encoding: chunked\r\n", chunk(body[:900]) + chunk(body[900:]) + b"0\r\n\r\n")
        assert c.response()[0] == 200


@pytest.mark.parametrize(("path", "auth"), ROUTES)
def test_a_large_content_length_is_refused_before_the_body_arrives(port, path, auth):
    before = refused("too_large")
    with Conn(port) as c:
        c.send(f"Content-Length: {LIMIT + 1}\r\n", path=path, auth=auth)
        status, headers, body = c.response()
        assert status == 413 and headers["connection"] == "close"
        assert json.loads(body) == {"detail": f"request body is larger than {LIMIT} bytes"}
        assert c.closed()
    assert refused("too_large") == before + 1


@pytest.mark.parametrize(("path", "auth"), ROUTES)
def test_an_endless_chunked_body_is_cut_off(port, path, auth):
    with Conn(port) as c:
        c.send("Transfer-Encoding: chunked\r\n", chunk(b" " * 1000), path=path, auth=auth)
        time.sleep(0.05)
        c.s.sendall(chunk(b" " * 1001))
        status, headers, _ = c.response()
        assert status == 413 and headers["connection"] == "close"
        assert c.closed()


@pytest.mark.parametrize("path", ["/v1/authorize", "/admin/chaos"])
@pytest.mark.parametrize("length", ["Transfer-Encoding: chunked", "Content-Length: 99999999999"])
def test_a_stranger_cannot_keep_sending_after_the_refusal(port, path, length):
    with Conn(port) as c:
        c.send(f"{length}\r\n", path=path, auth="")
        status, headers, _ = c.response()
        assert status == (401 if path == "/v1/authorize" else 403) and headers["connection"] == "close"
        assert c.closed()


def test_a_refusal_with_a_small_body_keeps_the_connection(port):
    with Conn(port) as c:
        for _ in range(2):
            c.send("Content-Length: 2\r\n", b"{}", auth="")
            status, headers, _ = c.response()
            assert status == 401 and "connection" not in headers


def test_a_body_that_trickles_in_times_out(port):
    before = refused("too_slow")
    with Conn(port) as c:
        t = time.perf_counter()
        c.send("Content-Length: 1000\r\n")
        for _ in range(4):  # bytes keep coming, so an idle timeout would never fire
            c.s.sendall(b" ")
            time.sleep(0.1)
        status, headers, _ = c.response()
        assert status == 408 and headers["connection"] == "close"
        assert 0.4 < time.perf_counter() - t < 2
        assert c.closed()
    assert refused("too_slow") == before + 1


def test_defaults(monkeypatch):
    for name in ("MAX_BODY_BYTES", "BODY_TIMEOUT_S"):
        monkeypatch.delenv(name, raising=False)
    assert (Settings().max_body_bytes, Settings().body_timeout_s) == (16_384, 5.0)


@pytest.mark.parametrize(("name", "raw"), [("MAX_BODY_BYTES", "0"), ("BODY_TIMEOUT_S", "0"), ("BODY_TIMEOUT_S", "nan")])
def test_bad_settings_are_refused(monkeypatch, name, raw):
    monkeypatch.setenv(name, raw)
    with pytest.raises(ValueError, match=name):
        Settings()
