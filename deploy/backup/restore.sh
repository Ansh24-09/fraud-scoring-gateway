#!/bin/sh
# Restore the audit ledger from a backup. See "Restore the ledger" in docs/operations.md.
#   restore.sh list              the backups on this server
#   restore.sh test [NAME]       restore into a throwaway server and compare; changes nothing
#   restore.sh restore NAME      replace the live database; the old one is kept under another name
. "$(dirname "$0")/common.sh"

admin() { psql -XqAt -v ON_ERROR_STOP=1 -d postgres "$@"; }

prepare() { # sets WORK and DUMP
  WORK="$(mktemp -d "$BACKUP_ROOT/.work-XXXXXX")"
  trap 'rm -rf "$WORK"' EXIT
  DUMP="$(unpack "$1" "$WORK")"
  sed -n 's/^table //p' "$BACKUP_ROOT/$1/manifest" >"$WORK/tables"
}

connected() {
  admin -v db="$PGDATABASE" <<'SQL'
SELECT count(*) FROM pg_stat_activity WHERE datname = :'db' AND backend_type = 'client backend';
SQL
}

case "${1:-}" in
  list)
    for name in $(backups); do
      if check_sums "$name"; then sums="checksum ok"; else sums="DAMAGED"; fi
      echo "$name  rows: $(manifest_value "$name" rows)  encrypted: $(manifest_value "$name" encrypted)  $sums"
    done
    ;;
  test)
    name="${2:-$(backups | tail -n 1)}"
    [ -n "$name" ] || die "there is no backup to test"
    prepare "$name"
    test_restore "$DUMP" "$WORK/tables" "$WORK" || die "RESTORE TEST FAILED for $name"
    log "restore test passed: every table in $name has the same rows and content as when it was backed up"
    ;;
  restore)
    [ -n "${2:-}" ] || die "usage: restore.sh restore NAME; see: restore.sh list"
    prepare "$2"
    [ "$(connected)" = 0 ] || die "something is using the database '$PGDATABASE'. Stop the gateway first"
    stamp="$(date -u +%Y%m%d%H%M%S)"
    new="${PGDATABASE}_restoring_$stamp" old="${PGDATABASE}_before_$stamp"
    createdb --maintenance-db=postgres -T template0 "$new"
    log "restoring $2 into $new"
    if ! restore_and_compare "$DUMP" "$WORK/tables" "$WORK" "$new"; then
      dropdb --maintenance-db=postgres "$new" || true
      die "the restore failed or doesn't match the backup. The live database was not changed"
    fi
    # Both renames or neither.
    admin -v db="$PGDATABASE" -v new="$new" -v old="$old" <<'SQL' ||
BEGIN;
ALTER DATABASE :"db" RENAME TO :"old";
ALTER DATABASE :"new" RENAME TO :"db";
COMMIT;
SQL
      die "could not swap the databases. The live one was not changed; the restored one is '$new'"
    log "done: '$PGDATABASE' now has the content of $2. The database from before is kept as '$old'"
    ;;
  *) die "usage: restore.sh list | test [NAME] | restore NAME" ;;
esac
