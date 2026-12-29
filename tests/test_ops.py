"""Backups, restores and alerts: the scripts in deploy/backup and the rules in deploy/alerts.

Whether each alert fires is tested by ``promtool test rules deploy/alerts/rules.test.yml``. Here the
rules are only checked against the code and the runbook.
"""

import asyncio
import os
import re
import shutil
import subprocess
import uuid
from pathlib import Path
from urllib.parse import unquote, urlsplit

import asyncpg
import pytest
from prometheus_client import REGISTRY

from gateway import metrics  # noqa: F401  (registers the metrics)
from gateway.ledger import INSERT, ensure_schema, insert_args

ROOT = Path(__file__).parent.parent
OPS = ROOT / "deploy" / "backup"
RULES = (ROOT / "deploy/alerts/rules.yml").read_text()
RUNBOOK = (ROOT / "docs/operations.md").read_text()
COMPOSE = (ROOT / "docker-compose.ops.yml").read_text()
DSN = os.getenv("TEST_POSTGRES_DSN")
CARD = "card-secret-1"


# --- Alert rules -------------------------------------------------------------


def alerts():
    return {block.split("\n", 1)[0].strip(): block for block in RULES.split("- alert: ")[1:]}


def test_every_alert_has_a_severity_a_duration_and_a_runbook_section():
    for name, block in alerts().items():
        assert re.search(r"labels: \{severity: (critical|warning|info|none)\}", block), name
        assert re.search(r"^ +for: \d+[mh]$", block, re.M), name
        assert f"/docs/operations.md#{name.lower()}\n" in block + "\n", name
        assert f"\n### {name}\n" in RUNBOOK, f"no runbook section for {name}"


def test_every_alert_has_a_unit_test():
    tested = (ROOT / "deploy/alerts/rules.test.yml").read_text()
    assert [name for name in alerts() if f'alertname="{name}"' not in tested] == []


def test_the_rules_use_metrics_that_exist():
    known = {s.name for m in REGISTRY.collect() for s in m.samples} | {m.name for m in REGISTRY.collect()}
    known |= {f"{m.name}{end}" for m in REGISTRY.collect() for end in ("_total", "_bucket", "_count", "_sum")}
    scripts = (OPS / "backup.sh").read_text() + (OPS / "probe.sh").read_text()
    used = set(re.findall(r"\bfraud_\w+", re.sub(r"#.*", "", RULES)))
    assert len(used) > 15
    assert {m for m in used if m not in known and m not in scripts} == set()


def test_runbook_links_lead_somewhere():
    slugs = {re.sub(r"[^\w\- ]", "", h.lower()).replace(" ", "-") for h in re.findall(r"^#+ (.+)$", RUNBOOK, re.M)}
    assert {link for link in re.findall(r"\]\(#([^)]+)\)", RUNBOOK) if link not in slugs} == set()


# --- Compose overlay ---------------------------------------------------------


def test_redis_is_persistent_and_never_evicts():
    commands = re.findall(r'command: \["redis-server".*?\]', COMPOSE, re.S)
    assert len(commands) == 2
    for command in commands:
        assert '"--appendonly", "yes"' in command
        assert '"--maxmemory-policy", "noeviction"' in command


# --- Alertmanager settings ---------------------------------------------------


def alertmanager_config(tmp_path, **env):
    out = tmp_path / "am.yml"
    env = {"PATH": os.environ["PATH"], "ALERT_CONFIG_FILE": str(out), **env}
    script = ROOT / "deploy/alerts/alertmanager.sh"
    p = subprocess.run(["sh", script, "--config-only"], env=env, capture_output=True, text=True)
    return p, out.read_text() if out.exists() else ""


def test_no_receiver_is_said_loudly(tmp_path):
    p, config = alertmanager_config(tmp_path, ALERT_HEARTBEAT_URL="https://example.com/beat")
    assert p.returncode == 0 and "NO RECEIVER IS CONFIGURED" in p.stderr
    assert "_configs" not in config


def test_webhook_and_email_are_quoted(tmp_path):
    p, config = alertmanager_config(
        tmp_path,
        ALERT_WEBHOOK_URL="https://example.com/a?b='c'#d",
        ALERT_EMAIL_TO="a@example.com",
        ALERT_EMAIL_FROM="b@example.com",
        ALERT_SMTP_HOST="mail:587",
        ALERT_SMTP_USER="u",
        ALERT_SMTP_PASSWORD="it's: #1",
    )
    assert p.returncode == 0 and p.stderr == ""
    assert "url: 'https://example.com/a?b=''c''#d'" in config
    assert "auth_password: 'it''s: #1'" in config
    assert (tmp_path / "am.yml").stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize(
    "env",
    [
        {"ALERT_EMAIL_TO": "a@example.com"},
        {"ALERT_WEBHOOK_URL": "https://example.com\ninjected: true"},
        {
            "ALERT_EMAIL_TO": "a@example.com",
            "ALERT_EMAIL_FROM": "b@example.com",
            "ALERT_SMTP_HOST": "mail:587",
            "ALERT_SMTP_USER": "u",
        },
    ],
)
def test_half_a_receiver_stops_alertmanager(tmp_path, env):
    p, _ = alertmanager_config(tmp_path, **env)
    assert p.returncode == 1 and "ERROR" in p.stderr


# --- Backup and restore, against a real Postgres -----------------------------


def pg_bin():
    """The directory with Postgres's programs: on PATH, in .stack, or where Debian and Ubuntu put them."""
    dirs = [Path(d) for d in os.environ["PATH"].split(":") if d]
    dirs += [ROOT / ".stack/bin", *sorted(Path("/usr/lib/postgresql").glob("*/bin"), reverse=True)]
    return next((d for d in dirs if all((d / t).exists() for t in ("initdb", "pg_ctl", "pg_dump", "psql"))), None)


def sql(db, query, *args):
    async def go():
        con = await asyncpg.connect(DSN, database=db)
        try:
            return await con.fetch(query, *args)
        finally:
            await con.close()

    return asyncio.run(go())


def add_rows(db, start, n):
    async def go():
        con = await asyncpg.connect(DSN, database=db)
        try:
            await ensure_schema(con)
            e = dict(caller="shop", card_id=CARD, merchant_id="mérchant|1", amount=12.34, ts=1.5, decision="APPROVE")
            e |= dict(path="model", score=0.1, reasons=["a\tb"], features={"amount": 1.0}, latency_ms=0.3)
            await con.executemany(INSERT, [insert_args(e | {"txn_id": f"t{i}"}) for i in range(start, start + n)])
        finally:
            await con.close()

    asyncio.run(go())


def content(db):
    return [tuple(r) for r in sql(db, "SELECT * FROM auth_ledger ORDER BY id")]


class Ops:
    def __init__(self, db, root, tools):
        url = urlsplit(DSN)
        self.db, self.root, self.textfiles = db, root / "backups", root / "textfile"
        self.root.mkdir()
        self.textfiles.mkdir()
        self.env = {
            "PATH": f"{tools}:{os.environ['PATH']}",
            "PGHOST": url.hostname,
            "PGPORT": str(url.port or 5432),
            "PGUSER": unquote(url.username),
            "PGPASSWORD": unquote(url.password or ""),
            "PGDATABASE": db,
            "BACKUP_ROOT": str(self.root),
            "TEXTFILE_DIR": str(self.textfiles),
        }

    def __call__(self, script, *args, **env):
        p = subprocess.run(["sh", OPS / script, *args], env=self.env | env, capture_output=True, text=True, timeout=120)
        self.output = p.stdout + p.stderr
        assert CARD not in self.output
        return p.returncode

    def names(self):
        return sorted(p.name for p in self.root.glob("fraud-*"))

    def metrics(self):
        text = (self.textfiles / "backup.prom").read_text()
        return {k: float(v) for k, v in (line.split() for line in text.splitlines() if line[0] != "#")}


@pytest.fixture
def ops(tmp_path):
    if not DSN:
        pytest.skip("TEST_POSTGRES_DSN not set")
    tools = pg_bin()
    if tools is None:
        pytest.skip("Postgres's client and server programs not found")
    maintenance = urlsplit(DSN).path.lstrip("/")
    db = f"ops_test_{uuid.uuid4().hex[:8]}"
    sql(maintenance, f"CREATE DATABASE {db}")
    yield Ops(db, tmp_path, tools)
    for r in sql(maintenance, "SELECT datname FROM pg_database WHERE starts_with(datname, $1)", db):
        sql(maintenance, f'DROP DATABASE "{r[0]}" WITH (FORCE)')


def test_a_backup_brings_back_identical_rows(ops):
    add_rows(ops.db, 0, 700)
    before = content(ops.db)
    assert ops("backup.sh", "now") == 0, ops.output
    assert "restore test passed" in ops.output
    (name,) = ops.names()
    m = ops.metrics()
    assert m["fraud_backup_last_run_success"] == m["fraud_backup_restore_test_success"] == 1
    assert m["fraud_backup_rows"] == 700 and m["fraud_backup_offsite_configured"] == 0
    assert m["fraud_backup_last_success_timestamp_seconds"] > 1.7e9
    assert {f.stat().st_mode & 0o777 for f in (ops.root / name).iterdir()} == {0o600}
    assert (ops.root / name).stat().st_mode & 0o777 == 0o700
    assert ops("backup.sh", "status") == 0, ops.output

    sql(ops.db, "DROP TABLE auth_ledger")
    assert ops("restore.sh", "restore", name) == 0, ops.output
    assert content(ops.db) == before
    add_rows(ops.db, 700, 1)  # the ID sequence and the unique index came back too
    assert len(content(ops.db)) == 701
    assert not list(ops.root.glob(".work-*"))


def test_a_restore_refuses_while_the_database_is_in_use(ops):
    add_rows(ops.db, 0, 3)
    assert ops("backup.sh", "now") == 0, ops.output

    async def go():
        con = await asyncpg.connect(DSN, database=ops.db)
        try:
            return await asyncio.to_thread(ops, "restore.sh", "restore", ops.names()[0])
        finally:
            await con.close()

    assert asyncio.run(go()) == 1
    assert "Stop the gateway first" in ops.output
    assert len(content(ops.db)) == 3


@pytest.mark.parametrize("file", ["ledger.dump", "manifest"])
def test_a_damaged_backup_is_refused(ops, file):
    add_rows(ops.db, 0, 3)
    assert ops("backup.sh", "now") == 0, ops.output
    path = ops.root / ops.names()[0] / file
    data = bytearray(path.read_bytes())
    data[len(data) // 2] ^= 1
    path.write_bytes(data)
    for args in (["test"], ["restore", ops.names()[0]]):
        assert ops("restore.sh", *args) == 1
        assert "damaged" in ops.output
    assert ops("backup.sh", "status") == 1
    assert len(content(ops.db)) == 3


def test_the_restore_test_notices_different_content(ops):
    add_rows(ops.db, 0, 3)
    assert ops("backup.sh", "now") == 0, ops.output
    backup = ops.root / ops.names()[0]
    manifest = (backup / "manifest").read_text()
    (backup / "manifest").write_text(re.sub(r"(auth_ledger\|3\|)\d+", r"\g<1>123", manifest))
    subprocess.run("sha256sum ledger.dump manifest > SHA256SUMS", shell=True, cwd=backup, check=True)
    assert ops("restore.sh", "test") == 1
    assert "RESTORE TEST FAILED" in ops.output
    assert ops("restore.sh", "restore", backup.name) == 1
    assert "live database was not changed" in ops.output


def test_a_failed_backup_is_loud_and_leaves_nothing_behind(ops):
    assert ops("backup.sh", "now") == 1  # no auth_ledger yet
    assert "no auth_ledger table" in ops.output
    add_rows(ops.db, 0, 3)
    assert ops("backup.sh", "now", PGPORT="1") == 1
    assert ops("backup.sh", "now", BACKUP_ENCRYPT_COMMAND="cat >/dev/null; false") == 1
    assert ops("backup.sh", "now", BACKUP_ENCRYPT_COMMAND="cat") == 1
    assert ops.metrics()["fraud_backup_last_run_success"] == 0
    assert ops.metrics()["fraud_backup_last_success_timestamp_seconds"] == 0
    assert ops.names() == [] and not list(ops.root.glob(".work-*"))
    assert ops("backup.sh", "status") == 1


def test_encryption_and_copy(ops, tmp_path):
    add_rows(ops.db, 0, 50)
    before = content(ops.db)
    rot = "tr 'A-Za-z' 'N-ZA-Mn-za-m'"  # stands in for a real cipher
    env = {"LC_ALL": "C", "BACKUP_ENCRYPT_COMMAND": rot, "BACKUP_COPY_COMMAND": f'cp -R "$BACKUP_PATH" "{tmp_path}/"'}
    assert ops("backup.sh", "now", **env) == 0, ops.output
    (name,) = ops.names()
    assert (tmp_path / name / "ledger.dump.enc").exists() and not (tmp_path / name / "ledger.dump").exists()
    m = ops.metrics()
    # Tested before encryption, because this server has no way to decrypt.
    assert m["fraud_backup_restore_test_success"] == m["fraud_backup_offsite_success"] == 1
    assert ops("restore.sh", "restore", name) == 1
    assert "set BACKUP_DECRYPT_COMMAND" in ops.output
    sql(ops.db, "DELETE FROM auth_ledger")
    assert ops("restore.sh", "restore", name, LC_ALL="C", BACKUP_DECRYPT_COMMAND=rot) == 0, ops.output
    assert content(ops.db) == before

    assert ops("backup.sh", "now", BACKUP_COPY_COMMAND="false") == 1
    assert ops.metrics()["fraud_backup_offsite_success"] == 0
    assert ops.metrics()["fraud_backup_last_run_success"] == 1


def test_old_backups_are_deleted_unless_the_ledger_shrank(ops):
    add_rows(ops.db, 0, 5)
    assert ops("backup.sh", "now") == 0, ops.output
    newest = ops.root / ops.names()[0]
    for day in range(1, 5):  # four old ones
        old = shutil.copytree(newest, ops.root / f"fraud-2020010{day}T000000Z")
        (old / "manifest").write_text(re.sub(r"created \d+", "created 1577836800", (old / "manifest").read_text()))
    sql(ops.db, "DELETE FROM auth_ledger WHERE txn_id = 't0'")
    assert ops("backup.sh", "now", BACKUP_KEEP_MIN="3") == 0, ops.output
    assert ops.metrics()["fraud_backup_shrunk"] == 1
    assert len(ops.names()) == 6
    add_rows(ops.db, 5, 5)
    assert ops("backup.sh", "now", BACKUP_KEEP_MIN="4") == 0, ops.output
    assert ops.metrics()["fraud_backup_shrunk"] == 0
    assert ops.names()[0] == "fraud-20200104T000000Z" and len(ops.names()) == 4
