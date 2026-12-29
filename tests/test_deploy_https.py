"""What docker-compose.prod.yml resolves to. Needs the Docker CLI but no running Docker.

deploy/caddy/verify.py starts the real stack and checks its behaviour.
"""

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SETTINGS = {
    "DOMAIN": "fraud.example.com",
    "API_KEYS": "checkout:" + "0" * 64,
    "POSTGRES_PASSWORD": "not-a-real-password",
    "GF_SECURITY_ADMIN_PASSWORD": "not-a-real-password-either",
}

pytestmark = pytest.mark.skipif(not shutil.which("docker"), reason="needs the Docker CLI")


def config(env: dict[str, str]) -> subprocess.CompletedProcess:
    files = ["-f", "docker-compose.yml", "-f", "docker-compose.prod.yml"]
    return subprocess.run(
        ["docker", "compose", "--env-file", os.devnull, *files, "config", "--format", "json"],
        cwd=ROOT,
        env={k: os.environ[k] for k in ("PATH", "HOME") if k in os.environ} | env,
        capture_output=True,
        text=True,
    )


def services(**extra: str) -> dict:
    r = config(SETTINGS | extra)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)["services"]


@pytest.mark.parametrize("name", SETTINGS)
def test_a_missing_setting_is_named(name):
    r = config({k: v for k, v in SETTINGS.items() if k != name})
    assert r.returncode != 0
    assert f"set {name} in .env" in r.stderr


def test_only_caddy_is_published_to_the_outside():
    published = {
        (name, p.get("host_ip"), p["published"], p["target"], p["protocol"])
        for name, s in services().items()
        for p in s.get("ports", [])
    }
    assert published == {
        ("caddy", None, "80", 80, "tcp"),
        ("caddy", None, "443", 443, "tcp"),
        ("grafana", "127.0.0.1", "3000", 3000, "tcp"),
    }


def test_caddy_shares_a_network_only_with_the_gateway():
    s = services()
    assert [n for n in s if "edge" in s[n].get("networks", {})] == ["caddy", "gateway"]
    assert list(s["caddy"]["networks"]) == ["edge"]


def test_unsafe_gateway_settings_cannot_be_turned_on():
    env = services(ALLOW_ANONYMOUS="true", ADMIN_TOKEN="change-me")["gateway"]["environment"]
    assert env["ALLOW_ANONYMOUS"] == "false"
    assert env["ADMIN_TOKEN"] == ""


def test_demo_credentials_are_gone():
    s = services()
    assert s["postgres"]["environment"]["POSTGRES_PASSWORD"] == SETTINGS["POSTGRES_PASSWORD"]
    assert s["gateway"]["environment"]["PGPASSWORD"] == SETTINGS["POSTGRES_PASSWORD"]
    assert "fraud:fraud" not in json.dumps(s)
    grafana = s["grafana"]["environment"]
    assert grafana["GF_SECURITY_ADMIN_PASSWORD"] == SETTINGS["GF_SECURITY_ADMIN_PASSWORD"]
    assert grafana["GF_AUTH_ANONYMOUS_ENABLED"] == "false"


def test_every_service_is_hardened():
    for name, s in services().items():
        assert s["read_only"], name
        assert s["cap_drop"] == ["ALL"], name
        assert s["security_opt"] == ["no-new-privileges:true"], name
        assert s["logging"]["options"] == {"max-size": "10m", "max-file": "5"}, name
        assert s["restart"] == ("no" if name == "preflight" else "unless-stopped"), name
        # docker-compose.ops.yml limits the memory of these three.
        assert "mem_limit" in s or name in {"redis", "redis-idempotency", "postgres"}, name


def test_caddy_is_pinned_and_keeps_its_certificates():
    caddy = services()["caddy"]
    assert caddy["image"].removeprefix("caddy:")[0].isdigit() and caddy["image"].count(".") == 2
    assert ("caddy-data", "/data") in {(v["source"], v["target"]) for v in caddy["volumes"]}
