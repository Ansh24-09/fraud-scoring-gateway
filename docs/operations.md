# Operating the gateway

What to do when an alert arrives, how to get the audit ledger back from a backup, and how to check that the safety nets work. You don't need to know Prometheus, Redis or Postgres to follow it.

Run every command on the server, in the project directory. To save typing, define this once per terminal (leave out the `prod` file if you don't use it):

```bash
dc() { docker compose -f docker-compose.yml -f docker-compose.prod.yml -f docker-compose.ops.yml "$@"; }
dc up -d        # start or update everything
dc ps           # what is running
dc logs --tail 50 gateway
```

- [First-time setup](#first-time-setup)
- [Check that backups work](#check-that-backups-work)
- [Restore the ledger](#restore-the-ledger)
- [Import spilled audit rows](#import-spilled-audit-rows)
- [What survives a restart](#what-survives-a-restart)
- [Redis memory: how much is enough](#redis-memory-how-much-is-enough)
- [Alerts, one by one](#alerts-one-by-one)

## First-time setup

> **Moving from a stack that ran without `docker-compose.ops.yml`:** Postgres then starts on a new, empty volume. The old rows stay behind in an unnamed volume. If you need them, first run `docker compose exec -T postgres pg_dump -U fraud -Fc fraud > old-ledger.dump`, and then, before the gateway first starts on the new stack, `dc up -d postgres` and `dc exec -T postgres pg_restore -U fraud --no-owner -d fraud < old-ledger.dump`. Redis starts empty too, so velocity checks see no history for the first 24 hours.

### Set up alerts

```bash
cp deploy/alerts/alerts.env.example deploy/alerts/alerts.env && chmod 600 deploy/alerts/alerts.env
# fill in a webhook, email, or both, then:
dc up -d alertmanager
```

* **Nothing configured:** alerts are still evaluated, but nobody is told. Alertmanager logs `NO RECEIVER IS CONFIGURED`, and the alert `NoAlertReceiver` stays on. You then only see alerts on Alertmanager's page, `http://localhost:9093`, through an SSH tunnel: `ssh -L 9093:localhost:9093 your-server`.
* **Half configured** (an email address without a mail server, say): Alertmanager refuses to start, and `dc logs alertmanager` says what is missing.
* The webhook receives [Alertmanager's JSON](https://prometheus.io/docs/alerting/latest/configuration/#webhook_config). Slack, Teams and Discord expect other formats, so they need a converter, or email.
* **Set `ALERT_HEARTBEAT_URL` too.** All of this runs on the server it watches. If the server dies, no alert is sent. The heartbeat calls a service elsewhere every minute or so, and that service alerts you when the calls stop. It is only called when a webhook or email is configured, because it stands for "alerts reach somebody".

Test the delivery: `dc stop probe`, wait ten minutes for `ProbeStale`, then `dc start probe`.

When no payments are expected at night, say so in `.env`, or `NoTraffic` will wake you up: `TRAFFIC_EXPECTED_UTC=6-22` (UTC hours; also `always`, the default, or `never`).

### Set up backups

Backups work without any setup: one a day, kept for 14 days, in the Docker volume `backups`. A restore is tested every week.

> **A backup on this server does not survive losing this server.** A dead disk, a deleted machine or an intruder takes the ledger and its backups together. Until you set up a copy elsewhere, the alert `BackupOnlyOnThisServer` stays on.

```bash
cp deploy/backup/backup.env.example deploy/backup/backup.env && chmod 600 deploy/backup/backup.env
docker build -t fraud-backup deploy/backup     # adds age (encryption), rclone and ssh
echo 'BACKUP_IMAGE=fraud-backup' >> .env
# edit backup.env, put key files in deploy/backup/secrets/, then:
dc up -d backup && dc exec backup sh /ops/backup.sh now
```

| Setting | Default | Meaning |
|---|---|---|
| `BACKUP_COPY_COMMAND` | none | Runs after each backup to copy `$BACKUP_PATH` (a directory called `$BACKUP_NAME`) elsewhere. If it fails you get an alert, and it is tried again. |
| `BACKUP_PULLED_FROM_ELSEWHERE` | `false` | `true` if another machine fetches the backups. That is safer, because an intruder here can't delete those copies, but this server can't tell whether it happens. Watch it over there. |
| `BACKUP_ENCRYPT_COMMAND` | none | Reads the backup on stdin, writes it encrypted to stdout. Backups contain card IDs, so encrypt anything that leaves the server. |
| `BACKUP_DECRYPT_COMMAND` | none | The reverse. Needed to restore. Leave it out and keep the key elsewhere if this server should not be able to read its own backups; each restore test then runs just before encryption. |
| `BACKUP_INTERVAL_S` | `86400` | Time between backups. Up to this much of the ledger is lost with the server. |
| `BACKUP_KEEP_DAYS`, `BACKUP_KEEP_MIN` | `14`, `7` | Older backups are deleted, but never the newest 7, and none while a restore test is failing or the ledger has shrunk. |
| `RESTORE_TEST_INTERVAL_S` | `604800` | Time between automatic restore tests. |

Two settings belong in `.env` instead: `BACKUP_IMAGE`, and `BACKUP_DIR` to use a directory such as `/srv/fraud-backups` instead of a volume. Give it a directory of its own, because its owner is changed. On a second disk it also survives the first disk failing.

**Keep the decryption key somewhere other than this server too. Without it, encrypted backups are worthless.**

Not in the backups: Redis (it rebuilds itself within 24 hours), metrics, and audit rows still waiting in the [spill file](#import-spilled-audit-rows).

## Check that backups work

```bash
dc exec backup sh /ops/backup.sh status
```

Every line should say `OK`. For proof rather than a report, make a backup now, copy it, and restore it into a throwaway Postgres server inside the backup container, comparing the row count and content of every table:

```bash
dc exec backup sh /ops/backup.sh now
dc exec backup sh /ops/restore.sh list          # every backup, with its checksum verified
dc exec backup sh /ops/restore.sh test NAME     # test an older one
```

None of these touches the live data. Twice a year, also fetch a backup from the *other* machine and restore it on a different computer. Only that tests the copy and the decryption key.

## Restore the ledger

For when rows were deleted or damaged, or the server is new. The current database is **renamed, not deleted**, so a mistake can be undone.

1. **Stop the gateway.** Payments get no answer until step 5, so tell the callers.
   ```bash
   dc stop gateway
   ```
2. **Choose a backup.** Usually the newest from *before* the damage.
   ```bash
   dc exec backup sh /ops/restore.sh list
   ```
   On a new server, first copy the backup's whole directory (`fraud-…`) into the backups volume, then run `list` again:
   ```bash
   dc up -d postgres backup
   dc cp ./fraud-20270101T020000Z backup:/backups/
   ```
   If it is encrypted, set `BACKUP_DECRYPT_COMMAND` in `backup.env`, put the key in `deploy/backup/secrets/` and run `dc up -d backup`.
3. **Restore it.**
   ```bash
   dc exec backup sh /ops/restore.sh restore fraud-20270101T020000Z
   ```
   It checks the checksum, loads the backup into a new database, compares every table with what was recorded at backup time, and only then swaps the two. If anything fails, it says so and the live database is unchanged. "Something is using the database" means that the gateway or another program is still connected.
4. **Look at it.**
   ```bash
   dc exec postgres psql -U fraud -c 'SELECT count(*), max(created_at) FROM auth_ledger'
   ```
5. **Start the gateway**, and import spilled rows if there are any.
   ```bash
   dc start gateway
   dc exec gateway python -m gateway.reimport
   ```

Decisions made after that backup are not in it. If the old database can still be read, copy its newer rows over. Rows that exist already are skipped:

```bash
dc exec postgres psql -U fraud -l     # shows the name, fraud_before_...
dc exec -T postgres sh -s <<'END'
cols="caller, txn_id, card_id, merchant_id, amount, event_ts, decision, path, score, reasons, features, model_version, latency_ms, created_at"
psql -U fraud -d fraud_before_XXXX -c "COPY (SELECT $cols FROM auth_ledger) TO STDOUT" |
  psql -U fraud -d fraud -v ON_ERROR_STOP=1 \
    -c "CREATE TEMP TABLE o AS SELECT $cols FROM auth_ledger LIMIT 0" -c "COPY o FROM STDIN" \
    -c "INSERT INTO auth_ledger ($cols) SELECT * FROM o ON CONFLICT (caller, txn_id) DO NOTHING"
END
```

Delete the old database only when you are sure: `dc exec postgres dropdb -U fraud fraud_before_XXXX`. It uses disk space until then.

## Import spilled audit rows

When Postgres can't take audit rows, the gateway writes them to a file instead, the spill file. Nothing imports it automatically. Once Postgres works again:

```bash
dc exec gateway python -m gateway.reimport
```

It is safe while the gateway is running, and safe to repeat: rows that are already in Postgres are skipped.

| It ends with | Meaning |
|---|---|
| exit code 0 | Done, or there was nothing to import. |
| exit code 1 | It could not finish. No row is lost. Check that Postgres works, then run it again. |
| exit code 2 | Done, but Postgres refused some rows. See [AuditRowsRejected](#auditrowsrejected). |

## What survives a restart

| | Container restart or crash | Power cut or server crash | Losing the server |
|---|---|---|---|
| Audit ledger (Postgres) | kept | kept | only what was backed up elsewhere |
| Velocity history, duplicate protection (Redis) | kept | all but about the last second | lost; velocity is complete again after 24 hours |
| Spilled audit rows | kept | the last seconds may be lost | lost |
| Rows on their way to Postgres, in the gateway's memory | written or spilled on a normal stop, lost on `kill -9` | lost | lost |

**Why "about the last second".** Redis writes every change to a log (`appendonly yes`), and the operating system puts that on the disk once a second (`appendfsync everysec`). Waiting for the disk on every change (`always`) would lose nothing, but each payment would then wait for it, often for longer than the 4 ms that the velocity check may take. Such payments are decided without velocity, a certain daily loss to avoid a rare one-second gap. A crash of Redis alone loses nothing, because the operating system already has the data.

**What it costs.** Now and then Redis rewrites its log and stops for a moment to do so: 4 ms with 330 MB of data on a laptop. A few payments at that moment may be decided as `degraded`. A very slow or full disk can also hold Redis up.

**Restarting.** Redis takes a moment to read the log: 2 to 5 seconds for about 330 MB on a laptop. Until then the gateway decides without velocity and duplicate protection.

On Linux, run this once, or a log rewrite can fail when memory is tight: `echo 'vm.overcommit_memory = 1' | sudo tee /etc/sysctl.d/90-redis.conf && sudo sysctl --system`

## Redis memory: how much is enough

Redis refuses writes at its limit, on purpose: deleting old entries would hide fraud. So the limit must be above what a busy day needs.

**Duplicate protection (`redis-idempotency`)** keeps every decision for 24 hours, at about 360 bytes each (330 to 390 measured, more with many reason codes or long transaction IDs):

> limit in MB = decisions on your busiest day × 360 / 1,000,000 × 1.5

The factor 1.5 keeps it below the first alert, at 70%.

| Decisions a day | `IDEMPOTENCY_REDIS_MAXMEMORY` | `IDEMPOTENCY_REDIS_MEM_LIMIT` |
|---|---|---|
| up to 950,000 | `512mb` (default) | `1280m` (default) |
| 2 million | `1100mb` | `2500m` |
| 5 million | `2700mb` | `5700m` |

At the default, about 1.5 million decisions within 24 hours fill it completely, and duplicate protection stops.

**Velocity history (`redis`)** has the same default, set with `REDIS_MAXMEMORY` and `REDIS_MEM_LIMIT`. It needs roughly 250 bytes for each decision of the last day, plus 110 bytes for each card seen in the last 30 days and 40 bytes for each different merchant such a card used (measured with short IDs). For 500,000 decisions a day and 2 million cards with 3 merchants each, that is about 600 MB, so `900mb`. **It keeps growing for the first 30 days**, so look at it again after a month:

```bash
dc exec redis redis-cli info memory | grep -E 'used_memory_human|maxmemory_human'
```

The second setting is the container's hard limit: 2 × the first + 256 MB. While Redis rewrites its log it can briefly need twice its memory, and above the hard limit Linux kills it. Set both in `.env`, then `dc up -d`. The server needs that much memory for real, plus 1 GB for Postgres (`POSTGRES_MEM_LIMIT`).

## Alerts, one by one

`critical` means now, `warning` means today, `info` means when you have time. An alert repeats while the problem lasts: every 4 hours, every day, or every week.

In watch-only mode no payment is blocked because of the gateway, so none of these stops a sale. They do mean that the scores or the audit trail can't be trusted for that time.

### GatewayDown

Prometheus can't reach the gateway, so callers probably can't either.

1. `dc ps gateway`, then `dc logs --tail 50 gateway`. A bad setting is named on the last lines (`The gateway can't start: …`). Correct it in `.env` and run `dc up -d`.
2. If it is running but doesn't answer, restart it: `dc restart gateway`.
3. Is the server out of memory or disk space? `free -h`, `df -h`.

### NoTraffic

No payment was scored for 15 minutes, although some were expected.

1. Send a test payment (the README has one). If it works, the problem is on the caller's side or in between: ask them, and check the proxy with `dc logs --tail 50 caddy`.
2. Also firing [AuthFailuresSpiking](#authfailuresspiking)? Then the caller uses a wrong key.
3. If quiet hours are normal, set `TRAFFIC_EXPECTED_UTC` ([setup](#set-up-alerts)).

### HighFallbackRate

More than 5% of decisions were made by the simple rules instead of the model, which miss much more fraud.

1. Is [RedisDown](#redisdown), [RedisMemoryAlmostFull](#redismemoryalmostfull) or [BreakerOpen](#breakeropen) firing? Start there.
2. The Grafana dashboard shows the reason. `feature_…` means Redis is slow or down, `model_…` that the model is slow, `no_model` that the model file is missing.
3. If everything is a little slow, the server is overloaded: `docker stats`.

### BreakerOpen

After many failures the gateway stops using a part for a while and tries it again every 2 seconds. It closes by itself when the part works.

* `features`: velocity checks. Look at Redis: `dc logs --tail 50 redis`.
* `idempotency`: duplicate protection. Look at `dc logs --tail 50 redis-idempotency`.
* `model`: the model is too slow or fails. See `dc logs --tail 50 gateway`, and `docker stats` for a busy CPU.

If nothing is wrong and payments flow, but the alert stays, restart the gateway: a crashed worker can leave its last value behind. With few payments (under about 5 a second per worker) breakers never open; `HighFallbackRate` covers that case.

### HighLatency

The slowest 1% of decisions take more than 10 ms. Look for a busy CPU (`docker stats`), a running backup, or a slow disk. If it is like this every day at busy hours, the server is too small.

### RequestsShed

The gateway refuses more than 1% of requests with a 503 because too many arrive at once. Those payments got no score unless the caller tried again. For a short peak, do nothing. If it returns, use a bigger server or more `WORKERS`; raising `MAX_CONCURRENT_REQUESTS` mostly makes everybody wait longer.

### DuplicateProtectionSkipped

Redis for duplicate protection is slow, full or down, so a payment that is sent twice may be scored twice.

1. `dc ps redis-idempotency` and `dc logs --tail 50 redis-idempotency`.
2. Full? See [RedisMemoryAlmostFull](#redismemoryalmostfull).

The ledger still keeps only the first decision for each transaction.

### AuthFailuresSpiking

More than 50 requests in 5 minutes had a missing or wrong key.

1. Did a key change recently? Ask the callers. The proxy's log (`dc logs caddy`) may show where the requests come from.
2. If it is nobody you know, block the address in the firewall. Guessing a key is hopeless, so the danger is load, not a break-in.

### CardNumbersRefused

A caller sends an ID that looks like a real card number. The gateway refuses it, so these payments are neither scored nor recorded.

1. Ask the caller what they put in that field. Don't ask them to send you an example.
2. If it is a real card number, they must stop and send a token instead. Card numbers may be in their own logs too.
3. If it is a harmless ID made of 13 to 19 digits, the check is wrong about it. Set `CARD_NUMBER_FIELDS` in `.env` to the fields that should still be checked, without this one, and run `dc up -d --wait`.

### AuditRowsLost

**Decisions were made that have no record anywhere.** Postgres could not take the rows, and the spill file could not be written.

1. Stop it from continuing: `df -h` for a full disk, `dc ps postgres` for Postgres.
2. `dc logs gateway | grep LOST` shows when and how many. Write that down for the auditors.
3. The rows can't be brought back from here. The callers may have their own record of the answers.

The alert ends an hour after the last loss, but the gap stays.

### AuditRowsSpilled

Postgres didn't take some rows, so they are safe in a file. Fix Postgres first (see [PostgresDown](#postgresdown)), then [import them](#import-spilled-audit-rows).

### AuditRowsNotImported

Rows have been waiting in the spill file for over an hour. They are missing from Postgres and from every backup. [Import them](#import-spilled-audit-rows).

### AuditRowsRejected

The last import finished, but Postgres refused some rows. They are only in a `.rejected-…` file:

```bash
dc exec gateway sh -c 'ls -l /var/lib/gateway; head -n 3 /var/lib/gateway/*.rejected-*'
```

A developer has to see why, correct the rows, append them to `ledger_spill.jsonl` and import again. Delete the rejected file afterwards; that ends the alert. It contains card IDs, so don't send it by email.

### PostgresDown

Decisions go on, and audit rows go to the spill file.

1. `dc ps postgres`, `dc logs --tail 50 postgres`, `df -h`.
2. `dc up -d postgres`. After a crash it repairs itself, which can take minutes. Don't delete its volume.
3. `password authentication failed` in the log: `POSTGRES_PASSWORD` was changed in `.env`, but that only counts when a database is first created. Put the old one back, or change it in the database too.
4. When it is back, [import the spilled rows](#import-spilled-audit-rows). If its data is damaged, [restore](#restore-the-ledger).

### RedisDown

`redis:6379` holds the velocity history: without it, card testing and other bursts go unnoticed. `redis-idempotency:6379` holds the duplicate protection.

1. `dc ps`, then `dc logs --tail 50 redis` (or `redis-idempotency`).
2. `dc up -d redis`. It keeps its data and needs some seconds to load it.
3. Restarting again and again? If `docker inspect -f '{{.State.OOMKilled}}' $(dc ps -aq redis)` says `true`, raise its [memory limit](#redis-memory-how-much-is-enough). If the log says `Bad file format reading the append only file`, the disk damaged the log. `dc stop redis`, then `dc run --rm --no-deps -it redis sh -c 'redis-check-aof --fix /data/appendonlydir/*.manifest'` cuts off everything from the first broken entry on. Start it again with `dc up -d redis`.

### RedisMemoryHigh

Over 70% of the limit for 10 minutes. You have time, but not much on a growing day. Raise the [limit](#redis-memory-how-much-is-enough). The restart takes seconds and keeps the data.

### RedisMemoryAlmostFull

Over 90%. At 100%, velocity checks or duplicate protection stop. Raise the [limit](#redis-memory-how-much-is-enough) now. Never "solve" it with another `maxmemory-policy`: that deletes history and hides fraud. If volume did not grow, find out who sends so many different transactions.

### RedisNotSaving

Redis can't write to its disk. It may refuse new data now, and a restart would forget the unsaved part. Usually the disk is full (`df -h`). `Can't save in background: fork` in the log means too little memory: see the `vm.overcommit_memory` line [above](#what-survives-a-restart).

### DiskNearlyFull

Less than 15% is free. `/disk/docker` is the disk with Docker's data, `/disk/backups` the one with the backups.

1. `df -h`, then `docker system df`.
2. Safe to delete: unused images (`docker image prune -a`), and old `fraud_before_…` databases from a [restore](#restore-the-ledger).
3. Fewer backups: lower `BACKUP_KEEP_DAYS`.

**Never run `docker volume prune` or `dc down -v`.** They delete the ledger and its backups.

### DiskFull

Less than 5% is free. When it reaches 0, audit rows are lost for good. Free some space now, as for [DiskNearlyFull](#disknearlyfull), or enlarge the disk.

### BackupTooOld

No backup for 2 hours longer than planned, or none at all.

1. `dc ps backup`; if it isn't running, `dc up -d backup`.
2. `dc logs --tail 50 backup` shows the reason. If it hangs in a copy command, `dc restart backup`.
3. `dc exec backup sh /ops/backup.sh now`

### BackupFailing

The last attempt failed. It is repeated every 15 minutes. `dc logs --tail 50 backup` shows why: Postgres is down, the disk is full, the encryption command fails, or the gateway has never created its table (`no auth_ledger table`).

### BackupCopyFailing

The backup was made, but `BACKUP_COPY_COMMAND` failed. `dc logs --tail 50 backup` shows its message: often an expired password, a full target or no network. Afterwards run `dc exec backup sh /ops/backup.sh now`.

### RestoreTestFailing

A backup could not be restored, its content was different, or no test has passed for too long.

1. `dc exec backup sh /ops/restore.sh test` shows why. Not enough free disk space is a harmless reason.
2. `DAMAGED` or a wrong checksum points to a failing disk. Copy the good backups elsewhere, then make a new one: `dc exec backup sh /ops/backup.sh now`.
3. Old backups aren't deleted until a test passes.

### LedgerShrank

The ledger has fewer rows than at the backup before. The gateway only adds rows, so somebody deleted some, or the gateway now uses another, emptier database (a new volume, for instance).

1. Compare: `dc exec backup sh /ops/restore.sh list`.
2. If you didn't delete them on purpose, treat it as a security incident: copy the backups off the server first, then [restore](#restore-the-ledger).

It ends with the next backup, because that one is compared with this one. From then on old backups are deleted again after 14 days.

### BackupOnlyOnThisServer

Backups exist, but only here. [Set up a copy](#set-up-backups). If another machine fetches them, set `BACKUP_PULLED_FROM_ELSEWHERE=true`.

### MonitoringDown

One of the helpers is down, so its alerts can't fire: `node` (disk, backups, Postgres, spill file), `redis` (both Redis servers), or `alertmanager` (all messages). `dc ps`, then `dc up -d`.

### ProbeStale

The `probe` or `backup` container stopped reporting, so alerts about Postgres, the spill file or backups look at old numbers. `dc ps`, `dc logs --tail 50 probe backup`, `dc up -d`. A backup that takes over 2 hours also causes this.

### NoAlertReceiver

Alerts go nowhere, and `ALERT_HEARTBEAT_URL` is not called either. You can only see this alert on Alertmanager's page. [Set up a receiver](#set-up-alerts).

### AlertsNotDelivered

The webhook or mail server refuses the messages. `dc logs --tail 50 alertmanager` shows its answer. If you have only one receiver, this message can't reach you either, which is one more reason for `ALERT_HEARTBEAT_URL`.

### Watchdog

Always on, by design. It drives the calls to `ALERT_HEARTBEAT_URL`. If your heartbeat service says that the calls stopped, the server, Docker, Prometheus or Alertmanager is down: log in and run `dc ps`.
