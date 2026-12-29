"""Start the production stack on this machine and check it from the outside: python3 deploy/caddy/verify.py

Uses throwaway secrets, the host name gateway.localhost (Caddy then signs its own certificate, so
nothing contacts Let's Encrypt), localhost ports 18080 to 18082 and its own Compose project, which it
removes again. Needs Docker, curl and openssl. Exits 1 if a check fails.
"""

from __future__ import annotations

import json
import os
import secrets
import socket
import ssl
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PROJECT = "ag-https"
HOST = "gateway.localhost"
HTTP, HTTPS, GRAFANA = 18080, 18081, 18082

# Only the ports differ from production. The long idempotency budget lets the overload check hold a slot.
OVERRIDE = f"""
services:
  caddy:
    ports: !override ["127.0.0.1:{HTTP}:80", "127.0.0.1:{HTTPS}:443"]
  grafana:
    ports: !override ["127.0.0.1:{GRAFANA}:3000"]
  alertmanager:
    ports: !reset []
  gateway:
    environment:
      WORKERS: ${{TEST_WORKERS:-2}}
      MAX_CONCURRENT_REQUESTS: ${{TEST_LIMIT:-16}}
      IDEMPOTENCY_BUDGET_MS: ${{TEST_IDEM_MS:-20}}
"""

# Stands in for the gateway to show which headers reach it.
ECHO = """
import http.server
class H(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        self.rfile.read(int(self.headers.get('content-length', 0)))
        body = '\\n'.join(f'{k.lower()}: {v}' for k, v in self.headers.items()).encode()
        self.send_response(200); self.send_header('content-length', str(len(body))); self.end_headers()
        self.wfile.write(body)
http.server.HTTPServer(('', 8000), H).serve_forever()
"""

SPOOFED = """X-Forwarded-For X-Forwarded-Host X-Forwarded-Proto X-Forwarded-Port Forwarded X-Real-IP True-Client-IP
    CF-Connecting-IP X-Client-IP X-Original-URL X-Rewrite-URL""".split()

OTHER_TARGETS = r"""/ /metrics /metrics/ /healthz /admin/chaos /docs /docs/oauth2-redirect /redoc /openapi.json
    /v1/authorize/ /v1/authorize? /v1/authorize?x=1 /v1/authorize; /V1/Authorize /v1/%61uthorize /v1%2Fauthorize
    //v1/authorize /v1//authorize /./v1/authorize /x/../v1/authorize /v1/authorize/../../metrics
    /v1/authorize/..%2f..%2fmetrics /v1/authorize/%2e%2e/%2e%2e/metrics /v1/authorize%00
    /v1/authorize%2f..%2f..%2fmetrics /v1/authorize\..\..\metrics //metrics /%6detrics /metrics%2f
    /v1/authorize#/metrics""".split()

failures = 0


def check(name: str, ok: bool, detail: object = "") -> None:
    global failures
    failures += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {name}" + (f"  [{detail}]" if detail != "" else ""), flush=True)


class Stack:
    def __init__(self, tmp: Path) -> None:
        self.env_file, self.override = tmp / "env", tmp / "override.yml"
        self.override.write_text(OVERRIDE)
        self.db_password, self.grafana_password = secrets.token_hex(32), secrets.token_hex(32)
        self.clean_env = {k: os.environ[k] for k in ("PATH", "HOME", "DOCKER_HOST") if k in os.environ}

    def configure(self, api_keys: str) -> None:
        self.env_file.touch(0o600)
        self.env_file.write_text(
            f"DOMAIN={HOST}\nAPI_KEYS={api_keys}\nPOSTGRES_PASSWORD={self.db_password}\n"
            f"GF_SECURITY_ADMIN_PASSWORD={self.grafana_password}\n"
        )

    def compose(self, *args: str, check: bool = True, **env: str) -> subprocess.CompletedProcess:
        cmd = ["docker", "compose", "-p", PROJECT, "--project-directory", str(ROOT), "--env-file", str(self.env_file)]
        for f in (*(ROOT / f"docker-compose{x}.yml" for x in ("", ".prod", ".ops")), self.override):
            cmd += ["-f", str(f)]
        r = subprocess.run([*cmd, *args], capture_output=True, text=True, env=self.clean_env | env)
        if check and r.returncode:
            raise RuntimeError(f"docker compose {args[0]} failed:\n{r.stdout[-3000:]}{r.stderr[-3000:]}")
        return r

    def sh(self, service: str, script: str) -> subprocess.CompletedProcess:
        return self.compose("exec", "-T", service, "sh", "-c", script, check=False)


def connect(sni: str = HOST, version: ssl.TLSVersion | None = None) -> ssl.SSLSocket:
    ctx = ssl.create_default_context()
    ctx.check_hostname, ctx.verify_mode = False, ssl.CERT_NONE
    if version:
        ctx.minimum_version = ctx.maximum_version = version
    return ctx.wrap_socket(socket.create_connection(("127.0.0.1", HTTPS), 40), server_hostname=sni)


def raw(request: str, sock: socket.socket | None = None) -> str:
    """Send exactly these bytes and return everything that comes back."""
    out = b""
    with sock or connect() as s:
        s.sendall(request.encode("latin-1"))
        try:
            while chunk := s.recv(65536):
                out += chunk
        except OSError:  # a reset after the answer
            pass
    return out.decode("latin-1")


def status(response: str) -> int:
    return int(response.split(" ", 2)[1]) if response.startswith("HTTP/") else 0


def http1(target: str, method: str = "POST", headers: str = "", body: str = "", host: str = HOST) -> str:
    return raw(
        f"{method} {target} HTTP/1.1\r\nHost: {host}\r\nConnection: close\r\n{headers}"
        f"Content-Type: application/json\r\nContent-Length: {len(body)}\r\n\r\n{body}"
    )


def plain_http(target: str, host: str = HOST) -> str:
    sock = socket.create_connection(("127.0.0.1", HTTP), 20)
    return raw(f"GET {target} HTTP/1.1\r\nHost: {host}\r\nConnection: close\r\n\r\n", sock)


def curl(*args: str) -> str:
    cmd = ["curl", "-s", "--path-as-is", "-m", "20", "--resolve", f"{HOST}:{HTTPS}:127.0.0.1", *args]
    return subprocess.run(cmd, capture_output=True, text=True).stdout


def payment() -> str:
    return json.dumps(
        {
            "txn_id": f"verify-{secrets.token_hex(6)}",
            "card_id": f"card-{secrets.token_hex(6)}",
            "merchant_id": "m00007",
            "amount": 42.5,
            "mcc": 1,
            "country": "IN",
            "card_country": "IN",
            "channel": "pos",
            "ts": time.time(),
        }
    )


def check_settings(stack: Stack) -> None:
    full = stack.env_file.read_text()
    for name in ("DOMAIN", "API_KEYS", "POSTGRES_PASSWORD", "GF_SECURITY_ADMIN_PASSWORD"):
        stack.env_file.write_text("".join(x for x in full.splitlines(True) if not x.startswith(name)))
        r = stack.compose("up", "-d", check=False)
        check(f"missing {name} stops up", r.returncode != 0 and f"set {name} in .env" in r.stderr, r.stderr.strip())
    stack.env_file.write_text(full)
    for env in (
        {"POSTGRES_PASSWORD": "fraud"},
        {"GF_SECURITY_ADMIN_PASSWORD": "admin"},
        {"ALLOW_ANONYMOUS": "true"},
        {"DOMAIN": "https://example.com"},
        {"DOMAIN": "203.0.113.7"},
    ):
        r = stack.compose("run", "--rm", "-T", "preflight", check=False, **env)
        said = [x for x in r.stderr.splitlines() if "Refusing to start" in x]
        check(f"unsafe {env} is refused", r.returncode == 1 and bool(said), *said)
    r = stack.compose("up", "-d", "gateway", check=False, ALLOW_ANONYMOUS="true")
    running = {*stack.compose("ps", "--services", "--status", "running").stdout.split()}
    check("up then stops before the gateway and Postgres", r.returncode != 0 and not {"gateway", "postgres"} & running)


def check_tls(ca: Path) -> None:
    shown = curl("--cacert", str(ca), "-w", "%{http_code} %{ssl_verify_result}", f"https://{HOST}:{HTTPS}/")
    check("certificate is valid for the domain, and / is a 404", shown == "404 0", shown)
    for version in (ssl.TLSVersion.TLSv1_2, ssl.TLSVersion.TLSv1_3):
        with connect(version=version) as s:
            check(f"{version.name} is accepted", True, s.version())
    target = ["-connect", f"127.0.0.1:{HTTPS}", "-servername", HOST]
    old = subprocess.run(
        ["openssl", "s_client", *target, "-tls1_1", "-cipher", "ALL:@SECLEVEL=0"],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
    )
    check("TLS 1.1 is refused", "alert protocol version" in old.stderr)
    r = plain_http("/x?a=1")
    check("HTTP redirects to HTTPS", status(r) == 308 and f"Location: https://{HOST}/x?a=1\r\n" in r)
    r = plain_http("/", host="203.0.113.7")
    check("HTTP with another host name is a 404", status(r) == 404, status(r))
    try:
        connect("other.example").close()
        check("another TLS server name is refused", False)
    except ssl.SSLError as e:
        check("another TLS server name is refused", True, e.reason)


def check_routes(auth: str) -> None:
    r = http1("/v1/authorize", headers=auth, body=payment())
    check("POST /v1/authorize decides", status(r) == 200 and '"decision"' in r, r.rsplit("\r\n", 1)[-1])
    hsts = "Strict-Transport-Security: max-age=31536000\r\n" in r
    check("HSTS is sent, Server is not", hsts and "\r\nServer:" not in r)
    r = http1("/v1/authorize", body=payment())
    check("no key is a 401 from the gateway", status(r) == 401, status(r))
    r = http1("/v1/authorize", headers=auth * 2, body=payment())
    check("the valid key sent twice is a 401", status(r) == 401, status(r))
    for extra in ("Upgrade: h2c\r\n", "Upgrade: websocket\r\n"):
        r = http1("/v1/authorize", headers=f"Connection: Upgrade\r\n{auth}{extra}", body=payment())
        check(f"{extra.strip()} is ignored", status(r) == 200, status(r))

    for method in ("GET", "POST"):
        got = {t: http1(t, method, auth, payment()) for t in OTHER_TARGETS}
        # A JSON "detail" would mean that the gateway answered. 400 is Go refusing a malformed target.
        bad = {t: status(r) for t, r in got.items() if status(r) not in (400, 404) or "detail" in r}
        malformed = [t for t, r in got.items() if status(r) == 400]
        check(f"{method} on {len(got)} other targets is a 404", not bad, bad or f"400 for {malformed}")
    methods = "GET HEAD PUT PATCH DELETE OPTIONS TRACE CONNECT post FOO".split()
    codes = {m: status(http1("/v1/authorize", m, auth, payment())) for m in methods}
    check("other methods on /v1/authorize are refused", {*codes.values()} <= {400, 404}, codes)
    r = http1(f"https://{HOST}/metrics", "GET")
    check("an absolute URL to /metrics is a 404", status(r) == 404, status(r))
    r = http1("/v1/authorize", headers=auth, body=payment(), host="other.example")
    check("another Host header is a 404", status(r) == 404, status(r))

    def http2(target: str) -> str:
        send = ["-H", auth.strip(), "-H", "content-type: application/json", "-d", payment()]
        args = ["--http2", "-w", "\n%{http_version} %{http_code}", *send, "--request-target", target]
        return curl("-k", *args, f"https://{HOST}:{HTTPS}")

    r = http2("/v1/authorize")
    check("HTTP/2 POST decides", '"decision"' in r and r.endswith("\n2 200"), r.splitlines()[-1])
    bad = {t: r.splitlines()[-1] for t in OTHER_TARGETS if (r := http2(t)) != "\n2 404"}
    refused = all(v in ("2 400", "2 000", "0 000") for v in bad.values())
    check("HTTP/2 POST on the other targets is a 404", refused, f"except {bad}")
    check("HTTP/3 is not offered", "alt-svc" not in curl("-k", "-I", f"https://{HOST}:{HTTPS}").lower())


def check_limits(auth: str) -> None:
    start = f"POST /v1/authorize HTTP/1.1\r\nHost: {HOST}\r\nConnection: close\r\n{auth}"
    big = payment() + " " * 4096
    r = http1("/v1/authorize", headers=auth, body=big)
    check("an oversized body is a 413", status(r) == 413, status(r))
    r = raw(f"{start}Transfer-Encoding: chunked\r\n\r\n{len(big):x}\r\n{big}\r\n0\r\n\r\n")
    check("an oversized chunked body is a 413", status(r) == 413, status(r))
    r = http1("/v1/authorize", headers=f"{auth}X-Pad: {'a' * 20000}\r\n", body=payment())
    check("oversized headers are a 431", status(r) == 431, status(r))
    began = time.monotonic()
    raw(start)
    took = time.monotonic() - began
    check("unfinished headers are cut off", took < 8, f"{took:.1f} s")
    began = time.monotonic()
    r = raw(f"{start}Content-Length: 300\r\n\r\n{{")
    took = time.monotonic() - began
    check("an unfinished body is cut off", took < 14 and status(r) != 200, f"{took:.1f} s, status {status(r)}")


def check_containers(stack: Stack) -> None:
    script = "touch /var/lib/gateway/t && rm /var/lib/gateway/t && ls /tmp/prom && ! touch /app/t 2>/dev/null"
    r = stack.sh("gateway", script)
    ok = r.returncode == 0 and ".db" in r.stdout
    check("the gateway writes its spill volume and metrics directory, but not /app", ok, r.stderr.strip())
    r = stack.sh("gateway", "cat /proc/1/status")
    ok = "CapEff:\t0000000000000000" in r.stdout and "NoNewPrivs:\t1" in r.stdout
    check("the gateway has no capabilities and can't gain any", ok)
    r = stack.sh("caddy", "for h in postgres redis prometheus grafana; do nslookup $h >/dev/null 2>&1 && echo $h; done")
    check("Caddy can't find the other services", r.stdout == "", r.stdout.split())
    time.sleep(2)
    r = stack.sh("postgres", "psql -U fraud -tAc 'select count(*) from auth_ledger'")
    check("decisions reach Postgres", r.stdout.strip().isdigit() and int(r.stdout) > 0, r.stdout.strip() or r.stderr)


def check_monitoring(stack: Stack) -> None:
    stack.compose("up", "-d", "prometheus", "grafana")
    base = f"http://127.0.0.1:{GRAFANA}"
    for _ in range(60):
        if '"ok"' in curl(f"{base}/api/health"):
            break
        time.sleep(1)
    code = ["-o", "/dev/null", "-w", "%{http_code}"]
    r = curl(*code, f"{base}/api/search")
    check("Grafana refuses anonymous viewers", r == "401", r)
    r = curl(*code, "-u", "admin:admin", f"{base}/api/search")
    check("Grafana refuses admin/admin", r == "401", r)
    r = curl("-u", f"admin:{stack.grafana_password}", f"{base}/api/search")
    check("Grafana shows the dashboard to the admin", "Fraud-scoring gateway" in r)
    # Only the gateway counts: other services are scraped too. A slow machine needs a while for the first scrape.
    query = "http://127.0.0.1:9090/api/v1/query?query=up%7Bjob%3D%22fraud-gateway%22%7D"
    deadline = time.monotonic() + 60
    while '"1"]' not in (r := stack.sh("prometheus", f"wget -qO- '{query}'")).stdout and time.monotonic() < deadline:
        time.sleep(1)
    check("Prometheus scrapes the gateway", '"1"]' in r.stdout, r.stdout.strip() or r.stderr.strip())


def check_overload(stack: Stack, auth: str) -> None:
    """One slot, held by a request that waits for a paused Redis: the next one gets the gateway's own 503."""
    stack.compose("up", "-d", "--no-deps", "--wait", "gateway", TEST_WORKERS="1", TEST_LIMIT="1", TEST_IDEM_MS="4000")
    stack.compose("pause", "redis-idempotency")
    try:
        body = payment()
        with connect() as held:
            held.sendall(
                f"POST /v1/authorize HTTP/1.1\r\nHost: {HOST}\r\n{auth}Content-Type: application/json\r\n"
                f"Content-Length: {len(body)}\r\n\r\n{body}".encode()
            )
            time.sleep(1)
            r = http1("/v1/authorize", headers=auth, body=payment())
        ok = status(r) == 503 and "retry-after: 1\r\n" in r.lower() and '{"detail":"overloaded, try again"}' in r
        check("a busy gateway's 503 and Retry-After pass through", ok, r.replace("\r\n", " | "))
        fetch = "import urllib.request as u; print(u.urlopen('http://127.0.0.1:8000/metrics').read().decode())"
        shed = stack.sh("gateway", f'python -c "{fetch}"').stdout.splitlines()
        count = [x for x in shed if x.startswith("fraud_shed_total")]
        check("the refused POST was sent once", count == ["fraud_shed_total 1.0"], count)
    finally:
        stack.compose("unpause", "redis-idempotency")


def check_forwarding(stack: Stack, auth: str, key: str) -> None:
    stack.compose("stop", "gateway")
    r = http1("/v1/authorize", headers=auth, body=payment())
    check("a stopped gateway is a 502", status(r) == 502, status(r))
    name = f"{PROJECT}-echo"
    net = ["--network", f"{PROJECT}_edge", "--network-alias", "gateway"]
    echo = ["docker", "run", "-d", "--rm", "--name", name, *net, f"{PROJECT}-gateway", "python", "-c", ECHO]
    subprocess.run(echo, check=True, capture_output=True)
    try:
        time.sleep(2)
        extra = "".join(f"{h}: spoofed\r\n" for h in SPOOFED)
        extra += "Idempotency-Key: k1\r\nX-API-Key: second\r\nX-API-Key: \r\n"
        r = http1("/v1/authorize", headers=auth + extra, body=payment())
        seen = r.split("\r\n\r\n", 1)[-1].split("\n")
        forwarded = [x for x in seen if x.startswith("x-forwarded")]
        ok = len(forwarded) == 3 and not any("spoofed" in x for x in seen)
        check("spoofed forwarding headers are replaced", ok, forwarded)
        keys = [x.partition(": ")[2] for x in seen if x.startswith("x-api-key")]
        check("the gateway sees all three X-API-Key headers, in order", keys == [key, "second", ""], len(keys))
        check("Idempotency-Key is kept", "idempotency-key: k1" in seen)
    finally:
        subprocess.run(["docker", "stop", "-t", "1", name], capture_output=True)


def check_logs(stack: Stack, key: str) -> None:
    http1(f"/v1/authorize?key={key}", headers=f"X-API-Key: {key}\r\n", body=payment())
    plain_http(f"/?key={key}")
    time.sleep(1)
    caddy = stack.compose("logs", "--no-color", "caddy").stdout
    logs = stack.compose("logs", "--no-color").stdout
    ok = "http.log.access" in caddy and "http.log.error" in caddy
    check("access and error logs were written", ok, f"{len(caddy.splitlines())} lines")
    check("no API key in any log", key not in logs)
    check("no password in any log", stack.db_password not in logs and stack.grafana_password not in logs)
    leaks = [x for x in ("card_id", "m00007", "X-Api-Key", '"headers"') if x in caddy]
    check("no request bodies or headers in Caddy's logs", not leaks, leaks)


def main() -> None:
    with tempfile.TemporaryDirectory() as d:
        stack = Stack(Path(d))
        stack.configure("placeholder")
        try:
            stack.compose("build", "-q", "gateway")
            # The metrics directory exists only once the gateway has started, so the tool runs without it.
            tool = ["env", "-u", "PROMETHEUS_MULTIPROC_DIR", "python", "-m", "gateway.apikey", "verify"]
            made = stack.compose("run", "--rm", "-T", "--no-deps", "gateway", *tool)
            _, key, _, entry = (x.strip() for x in made.stdout.strip().splitlines())
            auth = f"X-API-Key: {key}\r\n"
            stack.configure(entry)
            check_settings(stack)
            stack.compose("up", "-d", "--wait", "caddy")
            ca = Path(d) / "ca.crt"
            ca.write_text(stack.sh("caddy", "cat /data/caddy/pki/authorities/local/root.crt").stdout)
            check_tls(ca)
            check_routes(auth)
            check_limits(auth)
            check_containers(stack)
            check_monitoring(stack)
            check_overload(stack, auth)
            check_forwarding(stack, auth, key)
            check_logs(stack, key)
        finally:
            stack.compose("down", "-v", "--remove-orphans", "--rmi", "local", check=False)
    print(f"{failures} failed")
    sys.exit(bool(failures))


if __name__ == "__main__":
    main()
