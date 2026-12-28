#!/bin/bash
# Lint plus the full test suite, against throwaway Redis and Postgres servers.
# Any skipped test counts as a failure. Works with macOS's bash 3.2.
# Exit codes: 0 all good, 1 a check failed, 2 could not set up.
set -u

ROOT="$(cd "$(dirname "$0")/../../../.." && pwd -P)" || exit 2
cd "$ROOT" || exit 2

WORK=""
REDIS_PID=""
PG_PID=""
PYTEST_PID=""

setup_error() {
  echo "full-check: SETUP ERROR: $*" >&2
  exit 2
}

# stop PID SIGNAL: signal a child of this script, wait up to 10s, then kill it.
# Unreaped children keep their PID, so this can never hit an unrelated process.
stop() {
  [ -n "$1" ] || return 0
  kill "-$2" "$1" 2>/dev/null
  local i=0
  while kill -0 "$1" 2>/dev/null && [ "$i" -lt 100 ]; do
    sleep 0.1
    i=$((i + 1))
  done
  kill -KILL "$1" 2>/dev/null
  wait "$1" 2>/dev/null
}

cleanup() {
  local status=$?
  trap - EXIT
  trap '' INT TERM HUP
  stop "$PYTEST_PID" TERM
  stop "$REDIS_PID" TERM
  stop "$PG_PID" INT # "fast" shutdown: don't wait for clients
  [ -n "$WORK" ] && rm -rf "$WORK"
  exit "$status"
}
trap cleanup EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM

# --- Tools -------------------------------------------------------------------

find_tool() {
  if [ -x "$ROOT/.venv/bin/$1" ]; then
    echo "$ROOT/.venv/bin/$1"
  else
    command -v "$1"
  fi
}

find_server() {
  command -v "$1" && return 0
  [ -x "$ROOT/.stack/bin/$1" ] && echo "$ROOT/.stack/bin/$1"
}

RUFF="$(find_tool ruff)" || setup_error "ruff not found. Install requirements-dev.txt into .venv."
PYTEST="$(find_tool pytest)" || setup_error "pytest not found. Install requirements-dev.txt into .venv."
PYTHON="$(find_tool python3)" || setup_error "python3 not found."

MISSING=""
REDIS_SERVER="$(find_server redis-server)" || MISSING="$MISSING redis-server"
INITDB="$(find_server initdb)" || MISSING="$MISSING initdb(Postgres)"
POSTGRES="$(find_server postgres)" || MISSING="$MISSING postgres"
[ -z "$MISSING" ] || setup_error "missing server binaries:$MISSING
  Looked on PATH and in $ROOT/.stack/bin.
  Install Redis and Postgres or add their bin directories to PATH. Tests were NOT run."

# --- Temporary servers -------------------------------------------------------

# Kept directly under /tmp because Postgres rejects socket paths over about 100
# bytes, and macOS's $TMPDIR is already long.
WORK="$(mktemp -d /tmp/fullcheck.XXXXXX)" || setup_error "could not create a temporary directory."
mkdir "$WORK/redis" "$WORK/sock" || setup_error "could not write to $WORK."

PORTS="$("$PYTHON" -c '
import socket
socks = [socket.socket() for _ in range(2)]
for s in socks:
    s.bind(("127.0.0.1", 0))
print(*[s.getsockname()[1] for s in socks])
')" || setup_error "could not find free ports."
REDIS_PORT="${PORTS% *}"
PG_PORT="${PORTS#* }"

# wait_ready NAME PID LOG TEXT: readiness is read from the server's own log, so
# another server that happens to hold the port can't be mistaken for ours.
wait_ready() {
  local i=0
  while [ "$i" -lt 300 ]; do
    grep -q "$4" "$3" 2>/dev/null && return 0
    kill -0 "$2" 2>/dev/null || break
    sleep 0.1
    i=$((i + 1))
  done
  tail -n 20 "$3" >&2
  setup_error "$1 did not start (log above). Tests were NOT run."
}

# PG* variables from the caller's shell could redirect or reconfigure Postgres.
unset PGDATA PGHOST PGHOSTADDR PGPORT PGUSER PGPASSWORD PGDATABASE PGOPTIONS PGSERVICE PGSSLMODE

# LC_ALL=C: macOS Postgres can refuse to start when the locale is unset or invalid.
LC_ALL=C "$INITDB" -D "$WORK/pg" -U fraud -A trust -E UTF8 --no-sync >"$WORK/initdb.log" 2>&1 || {
  tail -n 20 "$WORK/initdb.log" >&2
  setup_error "initdb failed (log above). Tests were NOT run."
}

"$REDIS_SERVER" --bind 127.0.0.1 --port "$REDIS_PORT" --dir "$WORK/redis" \
  --save "" --appendonly no --daemonize no >"$WORK/redis.log" 2>&1 &
REDIS_PID=$!
LC_ALL=C "$POSTGRES" -D "$WORK/pg" -p "$PG_PORT" -c listen_addresses=127.0.0.1 \
  -c unix_socket_directories="$WORK/sock" -c fsync=off >"$WORK/pg.log" 2>&1 &
PG_PID=$!

wait_ready Redis "$REDIS_PID" "$WORK/redis.log" "Ready to accept connections"
wait_ready Postgres "$PG_PID" "$WORK/pg.log" "database system is ready to accept connections"
echo "full-check: Redis on 127.0.0.1:$REDIS_PORT, Postgres on 127.0.0.1:$PG_PORT, data in $WORK"

# --- Checks (all of them run, so one pass shows every problem) ---------------

FAILURES=""
fail() {
  FAILURES="${FAILURES}FAILED: $1
"
}

echo "== ruff check"
"$RUFF" check . || fail "ruff check"
echo "== ruff format --check"
"$RUFF" format --check . || fail "ruff format --check (fix with: ruff format .)"

echo "== pytest -q -rs"
# Run in the background because bash handles signals at once during `wait`, but
# only after a foreground command ends.
env -u REDIS_URL -u POSTGRES_DSN \
  TEST_REDIS_URL="redis://127.0.0.1:$REDIS_PORT/15" \
  TEST_POSTGRES_DSN="postgresql://fraud@127.0.0.1:$PG_PORT/postgres" \
  "$PYTEST" -q -rs --junitxml="$WORK/junit.xml" &
PYTEST_PID=$!
wait "$PYTEST_PID"
PYTEST_STATUS=$?
PYTEST_PID=""
[ "$PYTEST_STATUS" -eq 0 ] || fail "pytest (exit code $PYTEST_STATUS)"

# Expected failures (xfail) also appear as <skipped> in the report; leave them out.
SKIPPED="$("$PYTHON" -c '
import sys
import xml.etree.ElementTree as ET
print(sum(e.get("type") != "pytest.xfail" for e in ET.parse(sys.argv[1]).iter("skipped")))
' "$WORK/junit.xml" 2>/dev/null)" || SKIPPED=""
if [ -z "$SKIPPED" ]; then
  fail "could not read the pytest report, so skipped tests can't be ruled out"
elif [ "$SKIPPED" -ne 0 ]; then
  fail "$SKIPPED test(s) skipped; a skipped test is not a pass"
fi

echo
if [ -n "$FAILURES" ]; then
  printf '%s' "$FAILURES"
  exit 1
fi
echo "full-check: PASSED (lint, format and all tests; none skipped)"
