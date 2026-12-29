# Shared by backup.sh, restore.sh and probe.sh. Plain POSIX sh: it runs in Alpine and in the tests.
# The Postgres connection comes from PGHOST, PGUSER, PGDATABASE and PGPASSWORD in the environment,
# so no password is ever on a command line.
set -eu
umask 077 # files 0600, directories 0700: a backup contains card IDs

: "${BACKUP_ROOT:=/backups}" "${TEXTFILE_DIR:=/textfile}"
export PGCONNECT_TIMEOUT="${PGCONNECT_TIMEOUT:-10}"

# In the container, start as root only to fix the owner of our directories, then drop to postgres.
# Never recursive: BACKUP_DIR may be a host directory that holds other things.
if [ "$(id -u)" = 0 ]; then
  for path in "$BACKUP_ROOT" "$TEXTFILE_DIR" "$BACKUP_ROOT"/fraud-* "$BACKUP_ROOT"/fraud-*/*; do
    if [ -e "$path" ] && [ ! -L "$path" ]; then chown postgres:postgres "$path"; fi
  done
  exec gosu postgres sh "$0" "$@"
fi

log() { echo "$(date -u +%Y-%m-%dT%H:%M:%SZ) $*"; }
die() {
  log "ERROR: $*" >&2
  exit 1
}

# A backup is a directory that is renamed into place when complete, so one that is listed is whole.
backups() { ls "$BACKUP_ROOT" | grep -E '^fraud-[0-9]{8}T[0-9]{6}Z$' | sort || true; }
manifest_value() { sed -n "s/^$2 //p" "$BACKUP_ROOT/$1/manifest"; }
check_sums() { (cd "$BACKUP_ROOT/$1" && sha256sum -c SHA256SUMS >/dev/null 2>&1); }

# publish_metrics FILE: atomically replace a node_exporter textfile with stdin. World-readable, unlike the backups.
publish_metrics() {
  tmp="$TEXTFILE_DIR/.$1.$$"
  cat >"$tmp"
  chmod 0644 "$tmp"
  mv "$tmp" "$TEXTFILE_DIR/$1"
}

# fingerprint: one line per table, "schema.table|rows|content hash", of the database psql connects to.
fingerprint() { psql -XqAt -v ON_ERROR_STOP=1 -f "$(dirname "$0")/fingerprint.sql"; }

# unpack NAME DIR: verify a backup, decrypt it if needed, and print the path of the plain dump.
unpack() {
  [ -f "$BACKUP_ROOT/$1/manifest" ] || die "there is no backup called '$1'; see: restore.sh list"
  check_sums "$1" || die "$1 is damaged: its checksum does not match. Use another backup"
  if [ "$(manifest_value "$1" encrypted)" = yes ]; then
    [ -n "${BACKUP_DECRYPT_COMMAND:-}" ] || die "$1 is encrypted; set BACKUP_DECRYPT_COMMAND to read it"
    sh -c "$BACKUP_DECRYPT_COMMAND" <"$BACKUP_ROOT/$1/ledger.dump.enc" >"$2/plain.dump" || die "could not decrypt $1"
    echo "$2/plain.dump"
  else
    echo "$BACKUP_ROOT/$1/ledger.dump"
  fi
}

# restore_and_compare DUMP TABLES DIR DATABASE: load the dump into an empty database, compare every table.
restore_and_compare() {
  # Roles are not part of a dump, so ownership goes to whoever restores.
  pg_restore --exit-on-error --single-transaction --no-owner ${RESTORE_FLAGS:-} -d "$4" "$1" || return 1
  PGDATABASE="$4" fingerprint >"$3/restored" || return 1
  diff "$2" "$3/restored" >&2
}

# test_restore DUMP TABLES DIR: the same, in a temporary Postgres server of its own that is then thrown away.
# It uses no network and does not touch the live server. DIR must be private and have room for the data.
test_restore() (
  sock="$(mktemp -d "${TMPDIR:-/tmp}/rt.XXXXXX")" || exit 1
  trap 'pg_ctl -D "$3/pg" -m immediate stop >/dev/null 2>&1 || true; rm -rf "$sock" "$3/pg"' EXIT
  unset PGPASSWORD PGHOSTADDR PGPORT PGOPTIONS PGSSLMODE PGDATA
  export LC_ALL=C PGHOST="$sock" PGDATABASE=postgres
  initdb -D "$3/pg" -U "$PGUSER" -A trust -E UTF8 --no-sync >"$3/server.log" 2>&1 &&
    pg_ctl -D "$3/pg" -w -l "$3/server.log" -o "-c listen_addresses='' -k '$sock' -c fsync=off -c shared_buffers=32MB \
      -c max_connections=10 -c max_parallel_maintenance_workers=0" start >/dev/null || {
    tail -n 20 "$3/server.log" >&2
    exit 1
  }
  createdb -T template0 restore_test || exit 1
  RESTORE_FLAGS=--no-privileges
  restore_and_compare "$1" "$2" "$3" restore_test
)
