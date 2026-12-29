#!/bin/sh
# Scheduled backups of the audit ledger. See docs/operations.md.
#   backup.sh loop     back up every BACKUP_INTERVAL_S, and catch up after downtime
#   backup.sh now      back up, copy and test a restore now; fails if any of them fails
#   backup.sh status   say in words whether backups work; exit code 1 if they don't
. "$(dirname "$0")/common.sh"

: "${BACKUP_INTERVAL_S:=86400}" "${BACKUP_RETRY_S:=900}" "${BACKUP_KEEP_DAYS:=14}" "${BACKUP_KEEP_MIN:=7}"
: "${RESTORE_TEST_INTERVAL_S:=604800}"
for n in "$BACKUP_INTERVAL_S" "$BACKUP_RETRY_S" "$BACKUP_KEEP_DAYS" "$BACKUP_KEEP_MIN" "$RESTORE_TEST_INTERVAL_S"; do
  case "$n" in '' | *[!0-9]*) die "backup settings must be whole numbers, not '$n'" ;; esac
done
[ "$BACKUP_KEEP_MIN" -ge 1 ] || die "BACKUP_KEEP_MIN must be at least 1"

STATE="$BACKUP_ROOT/.state"
get() { cat "$STATE/$1" 2>/dev/null || echo "$2"; }
put() {
  mkdir -p "$STATE"
  echo "$2" >"$STATE/$1.tmp"
  mv "$STATE/$1.tmp" "$STATE/$1"
}
record() { # record STEP RESULT, 1 for success
  put "$1.result" "$2"
  if [ "$2" = 1 ]; then put "$1.ok" "$(date +%s)"; fi
}
newest() { backups | tail -n 1; }
newest_time() {
  n="$(newest)"
  if [ -n "$n" ]; then manifest_value "$n" created; else echo 0; fi
}
since() { echo $(($(date +%s) - $1)); }

# An encrypted backup can only be tested later if this server can decrypt it. Otherwise the plain
# dump is tested before it is encrypted.
testable() { [ -z "${BACKUP_ENCRYPT_COMMAND:-}" ] || [ -n "${BACKUP_DECRYPT_COMMAND:-}" ]; }
test_due() { [ "$(since "$(get test.ok 0)")" -ge "$RESTORE_TEST_INTERVAL_S" ]; }

work_dir() {
  WORK="$(mktemp -d "$BACKUP_ROOT/.work-XXXXXX")"
  export WORK
  trap 'rm -rf "$WORK"' EXIT
}

step_dump() {
  work_dir
  created="$(date +%s)"
  psql -XqAt -v ON_ERROR_STOP=1 -v tables="$WORK/tables" -f "$(dirname "$0")/dump.sql" || die "the dump failed"
  [ -f "$WORK/dumped" ] || die "pg_dump failed"
  rows="$(sed -n 's/^public\.auth_ledger|\([0-9]*\)|.*/\1/p' "$WORK/tables")"
  [ -n "$rows" ] || die "the database has no auth_ledger table; has the gateway ever reached this Postgres?"

  if ! testable && test_due; then
    if test_restore "$WORK/plain.dump" "$WORK/tables" "$WORK"; then record test 1; else record test 0; fi
  fi

  mkdir "$WORK/out"
  if [ -n "${BACKUP_ENCRYPT_COMMAND:-}" ]; then
    encrypted=yes file=ledger.dump.enc
    sh -c "$BACKUP_ENCRYPT_COMMAND" <"$WORK/plain.dump" >"$WORK/out/$file" || die "BACKUP_ENCRYPT_COMMAND failed"
    [ -s "$WORK/out/$file" ] || die "BACKUP_ENCRYPT_COMMAND wrote nothing"
    ! cmp -s "$WORK/plain.dump" "$WORK/out/$file" || die "BACKUP_ENCRYPT_COMMAND did not encrypt anything"
  else
    encrypted=no file=ledger.dump
    mv "$WORK/plain.dump" "$WORK/out/$file"
  fi
  {
    echo "created $created"
    echo "encrypted $encrypted"
    echo "rows $rows"
    sed 's/^/table /' "$WORK/tables"
  } >"$WORK/out/manifest"
  (cd "$WORK/out" && sha256sum "$file" manifest >SHA256SUMS && chmod 0600 ./*)
  sync # on disk before it gets its final name

  # The ledger only ever grows, so fewer rows than last time means that some were deleted or that
  # this is a different, emptier database. Good old backups must not be rotated away because of it.
  previous="$(newest)"
  if [ -n "$previous" ] && [ "$rows" -lt "$(manifest_value "$previous" rows)" ]; then
    put shrunk 1
    log "WARNING: the ledger has $rows rows, fewer than in $previous" >&2
  else
    put shrunk 0
  fi
  name="fraud-$(date -u +%Y%m%dT%H%M%SZ)"
  while [ -e "$BACKUP_ROOT/$name" ]; do # another backup in this very second
    sleep 1
    name="fraud-$(date -u +%Y%m%dT%H%M%SZ)"
  done
  mv "$WORK/out" "$BACKUP_ROOT/$name"
  put duration $(($(date +%s) - created))
  log "backed up $rows rows to $name (encrypted: $encrypted)"
}

# The operator's command gets the backup's directory and name, and decides where it goes.
step_copy() {
  name="$(newest)"
  BACKUP_PATH="$BACKUP_ROOT/$name" BACKUP_NAME="$name" sh -c "$BACKUP_COPY_COMMAND" || die "BACKUP_COPY_COMMAND failed"
  put copied "$name"
  log "copied $name off this server"
}

step_test() {
  work_dir
  name="$(newest)"
  dump="$(unpack "$name" "$WORK")"
  sed -n 's/^table //p' "$BACKUP_ROOT/$name/manifest" >"$WORK/tables"
  test_restore "$dump" "$WORK/tables" "$WORK" || die "RESTORE TEST FAILED for $name"
  log "restore test passed: $name matches the live database at the time of the backup"
}

# Each step runs in its own process, so that whatever happens to it, its result is recorded.
run() {
  put "$1.try" "$(date +%s)"
  if sh "$0" "step_$1"; then record "$1" 1; else
    record "$1" 0
    log "ERROR: the '$1' step failed; the reason is above" >&2
    return 1
  fi
}

prune() {
  [ "$(get test.result 1)" = 1 ] && [ "$(get shrunk 0)" = 0 ] || return 0
  backups | sort -r | tail -n +$((BACKUP_KEEP_MIN + 1)) | while read -r old; do
    [ "$(since "$(manifest_value "$old" created)")" -gt $((BACKUP_KEEP_DAYS * 86400)) ] || continue
    rm -rf "${BACKUP_ROOT:?}/$old"
    log "deleted $old, older than $BACKUP_KEEP_DAYS days"
  done
}

offsite() { [ -n "${BACKUP_COPY_COMMAND:-}" ] || [ "${BACKUP_PULLED_FROM_ELSEWHERE:-}" = true ]; }

gauge() { printf '# HELP %s %s\n# TYPE %s gauge\n%s %s\n' "$1" "$2" "$1" "$1" "$3"; }
write_metrics() {
  latest="$(newest)" rows=0 off=0
  if [ -n "$latest" ]; then rows="$(manifest_value "$latest" rows)"; fi
  if offsite; then off=1; fi
  {
    gauge fraud_backup_last_success_timestamp_seconds "When the newest backup that exists was made, 0 if none" "$(newest_time)"
    gauge fraud_backup_last_run_success "1 if the last backup attempt worked" "$(get dump.result 0)"
    gauge fraud_backup_interval_seconds "How often a backup should be made" "$BACKUP_INTERVAL_S"
    gauge fraud_backup_duration_seconds "How long the last backup took" "$(get duration 0)"
    gauge fraud_backup_rows "Ledger rows in the newest backup" "$rows"
    gauge fraud_backup_count "Backups kept on this server" "$(backups | wc -l | tr -d ' ')"
    gauge fraud_backup_shrunk "1 if the newest backup has fewer ledger rows than the one before" "$(get shrunk 0)"
    gauge fraud_backup_offsite_configured "1 if backups leave this server" "$off"
    if [ -n "${BACKUP_COPY_COMMAND:-}" ]; then
      gauge fraud_backup_offsite_success "1 if the last copy off this server worked" "$(get copy.result 0)"
    fi
    gauge fraud_backup_restore_test_success "1 if the last restore test passed" "$(get test.result 0)"
    gauge fraud_backup_restore_test_timestamp_seconds "When a restore test last passed, 0 if never" "$(get test.ok 0)"
    gauge fraud_backup_restore_test_interval_seconds "How often a restore should be tested" "$RESTORE_TEST_INTERVAL_S"
  } | publish_metrics backup.prom
}

retry_ok() { [ "$(since "$(get "$1.try" 0)")" -ge "$BACKUP_RETRY_S" ]; }

tick() {
  if [ "$(since "$(newest_time)")" -ge "$BACKUP_INTERVAL_S" ] && retry_ok dump; then run dump || true; fi
  if [ -n "$(newest)" ]; then
    if [ -n "${BACKUP_COPY_COMMAND:-}" ] && [ "$(get copied "")" != "$(newest)" ] && retry_ok copy; then
      run copy || true
    fi
    if testable && test_due && retry_ok test; then run test || true; fi
    prune
  fi
  write_metrics
}

status() {
  bad=0
  say() { # say RESULT GOOD BAD
    if [ "$1" = 1 ]; then echo "OK       $2"; else
      echo "PROBLEM  $3"
      bad=1
    fi
  }
  latest="$(newest)"
  if [ -z "$latest" ]; then say 0 "" "there is no backup"; else
    age="$(since "$(newest_time)")" fresh=0 sums=0
    if [ "$age" -le $((BACKUP_INTERVAL_S + 7200)) ]; then fresh=1; fi
    if check_sums "$latest"; then sums=1; fi
    about="$latest is $((age / 3600)) hours old and has $(manifest_value "$latest" rows) rows"
    say "$fresh" "the newest backup, $about" "the newest backup is too old: $about"
    say "$sums" "its checksum matches" "its checksum does not match: it is damaged"
  fi
  say "$(get dump.result 0)" "the last backup attempt worked" "the last backup attempt failed"
  say "$(get test.result 0)" "the last restore test passed" "the last restore test failed, or there was none"
  if [ "$(get shrunk 0)" != 0 ]; then say 0 "" "the ledger has fewer rows than in the backup before"; fi
  if [ -n "${BACKUP_COPY_COMMAND:-}" ]; then say "$(get copy.result 0)" "the last copy off this server worked" "the last copy off this server failed"; fi
  offsite || echo "WARNING  backups stay on this server: losing the server loses the ledger and its backups"
  return "$bad"
}

case "${1:-}" in
  loop)
    rm -rf "$BACKUP_ROOT"/.work-* # left by a container that was killed
    log "backing up every $BACKUP_INTERVAL_S s, keeping $BACKUP_KEEP_DAYS days and at least $BACKUP_KEEP_MIN backups"
    offsite || log "WARNING: BACKUP_COPY_COMMAND is not set. These backups do not survive losing this server" >&2
    sleep "${BACKUP_START_DELAY_S:-60}" # on a new server the gateway creates its table first
    while :; do
      tick
      sleep "${BACKUP_CHECK_S:-60}"
    done
    ;;
  now)
    failed=0
    if run dump; then
      if [ -n "${BACKUP_COPY_COMMAND:-}" ]; then run copy || failed=1; fi
      if testable; then run test || failed=1; fi
      prune
    else failed=1; fi
    write_metrics
    exit "$failed"
    ;;
  status) status ;;
  step_dump | step_copy | step_test) "$1" ;; # used by run()
  *) die "usage: backup.sh loop|now|status" ;;
esac
